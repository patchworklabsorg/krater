package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

const (
	job1, job2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
	project1   = "33333333-3333-3333-3333-333333333333"
	jobToken   = "job-token-very-secret"
	siteToken  = "site-token-very-secret"
)

func sha(text string) string { sum := sha256.Sum256([]byte(text)); return hex.EncodeToString(sum[:]) }

// pollKrater answers polls, and serves the runner and the image.
type pollKrater struct {
	*httptest.Server
	mu       sync.Mutex
	polls    []pollRequest
	status   int
	header   map[string]string
	answer   pollAnswer
	raw      string
	runner   string
	image    string
	served   []string          // paths
	own      map[string]string // the sum of each machine's own token
	newcomer string            // what a machine without one is told; blank: it gets its token
	cancels  map[string]bool   // sums that an admin cancelled
	old      bool              // a Krater from before machines had tokens
	askFails int               // the status of every answer to a machine that asks
	asked    int
	asSite   int // polls with the site's token
	onSIF    func()
	onRunner func()
}

func newPollKrater(t *testing.T) *pollKrater {
	k := &pollKrater{status: 200, runner: "RUNNER", image: "IMAGE", own: map[string]string{}, cancels: map[string]bool{},
		answer: pollAnswer{PollSeconds: 30, StopBy: time.Now().Add(8 * time.Hour).Format(time.RFC3339)}}
	k.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		k.mu.Lock()
		defer k.mu.Unlock()
		token := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
		switch r.URL.Path {
		case "/partner/v1/token":
			var p struct {
				pollRequest
				TokenSHA256 string `json:"token_sha256"`
			}
			if k.old {
				w.WriteHeader(404)
				return
			}
			if json.NewDecoder(r.Body).Decode(&p) != nil || len(p.TokenSHA256) != 64 || len(p.GPUs) == 0 || token != siteToken {
				t.Error("an agent that asks for a token in a way that Krater can't read")
			}
			k.asked++
			if k.askFails != 0 {
				w.WriteHeader(k.askFails)
				return
			}
			state := k.newcomer
			switch have := k.own[p.Machine]; {
			case have == p.TokenSHA256:
				state = tokenAssigned
			case k.cancels[p.TokenSHA256]:
				state = tokenCancelled
			case have != "":
				state = tokenTaken
			case state == "":
				state, k.own[p.Machine] = tokenAssigned, p.TokenSHA256
			}
			_ = json.NewEncoder(w).Encode(map[string]string{"state": state})
		case "/partner/v1/poll":
			var p pollRequest
			if json.NewDecoder(r.Body).Decode(&p) != nil {
				t.Error("a poll that Krater can't read")
			}
			own := !k.old && k.own[p.Machine] == sha(token)
			if !own && (token != siteToken || (!k.old && k.own[p.Machine] != "")) {
				w.WriteHeader(403)
				return
			}
			if !own {
				k.asSite++
			}
			k.polls = append(k.polls, p)
			for name, value := range k.header {
				w.Header().Set(name, value)
			}
			w.WriteHeader(k.status)
			if k.raw != "" {
				_, _ = io.WriteString(w, k.raw)
				return
			}
			_ = json.NewEncoder(w).Encode(k.answer)
		case "/runner/v1/krater-runner":
			k.served = append(k.served, r.URL.Path)
			if k.onRunner != nil {
				k.onRunner()
			}
			_, _ = io.WriteString(w, k.runner)
		case "/sif":
			k.served = append(k.served, r.URL.Path)
			if k.onSIF != nil {
				k.onSIF()
			}
			_, _ = io.WriteString(w, k.image)
		}
	}))
	t.Cleanup(k.Close)
	return k
}

// An update finds these lines in the journal, or puts every new agent out again.
func TestTheSetupScriptKnowsWhatTheAgentSays(t *testing.T) {
	script, err := os.ReadFile("setup-machine.sh")
	if err != nil {
		t.Fatal(err)
	}
	for _, line := range []string{saysHolds, saysUnsafe, saysBusy} {
		if !strings.Contains(string(script), line) {
			t.Errorf("setup-machine.sh doesn't look for %q", line)
		}
	}
}

func (k *pollKrater) set(change func()) { k.mu.Lock(); defer k.mu.Unlock(); change() }

func (k *pollKrater) seen() []pollRequest { k.mu.Lock(); defer k.mu.Unlock(); return k.polls }

func (k *pollKrater) last() pollRequest {
	k.mu.Lock()
	defer k.mu.Unlock()
	return k.polls[len(k.polls)-1]
}

func (k *pollKrater) job(id string, gpus ...int) assignment {
	return assignment{ID: id, Label: "krater-" + id[:4], Project: project1, GPUIndexes: gpus, DiskGB: 10, RunnerSHA256: sha(k.runner),
		Env: map[string]string{"KRATER_JOB_TOKEN": jobToken, "KRATER_RUNNER_URL": k.URL},
		SIF: &SIF{SHA256: sha(k.image), Bytes: int64(len(k.image)), URL: k.URL + "/sif?secret-signature"}}
}

type fakeProcess struct {
	h       *fakeHost
	spec    JobSpec
	runner  string
	folder  string
	exit    chan int
	stopped bool
	killed  int
	stuck   bool
	cleaned bool
}

func (p *fakeProcess) Wait() int { return <-p.exit }
func (p *fakeProcess) Stop()     { p.h.set(func() { p.stopped = true }) }
func (p *fakeProcess) Clean()    { p.h.set(func() { p.cleaned = true }) }
func (p *fakeProcess) Tail() string {
	return "the runner said this"
}

func (p *fakeProcess) Kill() error {
	p.h.mu.Lock()
	defer p.h.mu.Unlock()
	p.killed++
	if p.stuck {
		return errors.New("stuck")
	}
	select {
	case p.exit <- 137:
	default:
	}
	return nil
}

type fakeHost struct {
	mu                      sync.Mutex
	gpus                    []GPU
	gpuErr                  error
	free                    int64
	inUse                   bool
	started                 map[string]*fakeProcess
	left                    []string
	ending                  []string // the ids that EndOld was asked for
	startErr                error
	hang                    chan struct{}    // when set, the driver answers when it closes
	asked                   int              // questions to the driver that have no answer yet
	images                  string           // when set, the files there take of `free`
	used                    map[string]int64 // by the folder's name, or with that of the folder above it
	proof                   int
	proofs                  []JobSpec
	proofing                chan struct{} // when set, a proof takes until it closes
	verified                []string      // the images that were checked
	unsigned                error         // what the check says
	shellProof, shellProofs int           // the exit code of the test with a shell, and how many there were

	addresses []localAddress

	counters func() hostCounters
	gpuUse   func() map[string]gpuReading
}

func (h *fakeHost) Verify(_ context.Context, image string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.verified = append(h.verified, image)
	return h.unsigned
}

func (h *fakeHost) Counters(string) hostCounters {
	h.mu.Lock()
	read := h.counters
	h.mu.Unlock()
	if read == nil {
		return hostCounters{}
	}
	return read()
}

func (h *fakeHost) GPUUse() map[string]gpuReading {
	h.mu.Lock()
	read := h.gpuUse
	h.mu.Unlock()
	if read == nil {
		return nil
	}
	return read()
}

func (h *fakeHost) set(change func()) { h.mu.Lock(); defer h.mu.Unlock(); change() }

func (h *fakeHost) GPUs() ([]GPU, string, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if hang := h.hang; hang != nil {
		h.asked++
		h.mu.Unlock()
		<-hang
		h.mu.Lock()
		h.asked--
	}
	return slices.Clone(h.gpus), "12.8", h.gpuErr
}

func (h *fakeHost) Free(string) (int64, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	free := h.free
	if h.images != "" {
		files, _ := os.ReadDir(h.images)
		for _, f := range files {
			if info, err := f.Info(); err == nil {
				free -= info.Size()
			}
		}
	}
	return free, nil
}

func (h *fakeHost) Used(folders ...string) (int64, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	total := int64(0)
	for _, folder := range folders {
		if _, err := os.Stat(folder); err != nil {
			return 0, err
		}
		total += h.used[filepath.Base(folder)] + h.used[filepath.Base(filepath.Dir(folder))+"/"+filepath.Base(folder)]
	}
	return total, nil
}
func (h *fakeHost) Limits(share float64) Limits {
	return Limits{MemoryBytes: int64(share * (100 << 30)), CPUs: 10 * share}
}
func (h *fakeHost) Addresses() ([]localAddress, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.addresses, nil
}

func (h *fakeHost) InUse() bool { h.mu.Lock(); defer h.mu.Unlock(); return h.inUse }

// Leftovers ends every job on the machine, as the real one does, also those of the agent that asks.
func (h *fakeHost) Leftovers() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	for _, p := range h.started {
		p.killed++
	}
	return slices.Clone(h.left)
}

func (h *fakeHost) EndOld(id string) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.ending = append(h.ending, id)
	return !slices.Contains(h.left, id)
}

func (h *fakeHost) Start(id, folder, runner string, spec JobSpec) (jobProcess, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.started[id] != nil {
		return nil, errors.New("started twice")
	}
	if h.startErr != nil {
		return nil, h.startErr
	}
	p := &fakeProcess{h: h, spec: spec, runner: runner, folder: folder, exit: make(chan int, 1)}
	h.started[id] = p
	return p, nil
}

func (h *fakeHost) Prove(ctx context.Context, _ string, spec JobSpec, shell bool) int {
	h.mu.Lock()
	code, wait := h.proof, h.proofing
	if shell {
		h.shellProofs++
		code = h.shellProof
	} else {
		h.proofs = append(h.proofs, spec)
	}
	h.mu.Unlock()
	if wait != nil {
		select {
		case <-wait:
		case <-ctx.Done():
			return ExitInterrupted
		}
	}
	return code
}

func (h *fakeHost) process(id string) *fakeProcess {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.started[id]
}

func gpu(n int, name string) GPU { return GPU{GPUDevice{fmt.Sprintf("GPU-%d", n), n}, name, 24576} }

const goodAgentConfig = `{"krater_url": "https://krater.test", "site_networks": ["203.0.113.0/24"], "echo_url": "https://echo.test",
	"relay": {"endpoint": "relay.test:51820", "public_key": "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
	"addresses": ["198.18.0.2", "198.18.0.3", "198.18.0.4", "198.18.0.5"]}}`

// newAgent is one that has proven its sandbox, with two GPUs of one model.
func newAgent(t *testing.T, k *pollKrater, h *fakeHost) *Agent {
	t.Helper()
	for _, d := range []*time.Duration{&imageRetry, &killEvery, &leftoverEvery, &sharedAgain} {
		was := *d
		*d = 10 * time.Millisecond
		t.Cleanup(func() { *d = was })
	}
	c, err := parseAgentConfig([]byte(goodAgentConfig))
	if err != nil {
		t.Fatal(err)
	}
	c.KraterURL = k.URL
	if h.gpus == nil {
		h.gpus = []GPU{gpu(1, "A"), gpu(2, "A")}
	}
	if h.free == 0 {
		h.free = 1020 << 30
	}
	h.started = map[string]*fakeProcess{}
	return againAgent(t, k, h, c, t.TempDir())
}

func againAgent(t *testing.T, k *pollKrater, h *fakeHost, c *AgentConfig, state string) *Agent {
	t.Helper()
	a := &Agent{Config: c, Token: siteToken, State: state, HTTP: k.Client(), Host: h}
	if err := a.Setup(); err != nil {
		t.Fatal(err)
	}
	a.proven, a.shells.passed = true, true
	t.Cleanup(func() { // nothing may write to the folder when the test removes it
		h.set(func() {
			for _, p := range h.started {
				p.stuck = false
			}
			h.left = nil
		})
		until(t, "all jobs are gone", func() bool {
			for _, j := range a.held(nil) {
				a.stop(j.ID, "the test ends")
				a.kill(j.ID)
			}
			a.mu.Lock()
			defer a.mu.Unlock()
			return a.idle() && !a.proving
		})
	})
	return a
}

func until(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(10 * time.Second); !ok(); time.Sleep(2 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("never: %s", what)
		}
	}
}

func (a *Agent) pollAll() {
	for _, m := range a.machines {
		a.poll(context.Background(), m)
	}
}

func phaseOf(p pollRequest, id string) string {
	for _, j := range p.Jobs {
		if j.ID == id {
			if j.Detail != nil {
				return j.Phase + ": " + *j.Detail
			}
			return j.Phase
		}
	}
	return ""
}

func running(t *testing.T, a *Agent, k *pollKrater, h *fakeHost, jobs ...assignment) {
	t.Helper()
	k.set(func() { k.answer.Jobs = jobs })
	a.pollAll()
	for _, j := range jobs {
		until(t, "it runs", func() bool { return h.process(j.ID) != nil })
	}
	k.set(func() { k.answer.Jobs = nil })
}

func TestAJobFromItsAssignmentToTheLastPoll(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 1)}
	k.onSIF = func() { // Krater still has the environment now: no poll has reported the job
		info, err := os.Stat(filepath.Join(a.State, "jobs", job1, "env.json"))
		if err != nil || info.Mode().Perm() != 0o600 {
			t.Errorf("the environment isn't kept: %v", err)
		}
	}
	a.pollAll()
	until(t, "it runs", func() bool { return h.process(job1) != nil })
	p := h.process(job1)
	if image, _ := os.ReadFile(p.spec.SIF); string(image) != "IMAGE" {
		t.Errorf("image %q", image)
	}
	if text, _ := os.ReadFile(p.runner); string(text) != "RUNNER" {
		t.Errorf("runner %q", text)
	}
	if len(p.spec.GPUs) != 1 || p.spec.GPUs[0].UUID != "GPU-2" || p.spec.Relay.Address != "198.18.0.3" || p.spec.Relay.KeyFile != a.keys[1].File ||
		p.spec.Relay.Endpoint != "relay.test:51820" {
		t.Errorf("%+v", p.spec)
	}
	if l := p.spec.Limits; l.MemoryBytes != 50<<30 || l.CPUs != 5 || l.Processes != 4096 || l.DiskBytes != 10<<30 || l.DiskReserve != 20<<30 {
		t.Errorf("%+v", l)
	}
	if !slices.Equal(p.spec.SiteNetworks, []string{"203.0.113.0/24"}) {
		t.Errorf("the site's networks: %v", p.spec.SiteNetworks)
	}
	if by, err := os.ReadFile(filepath.Join(p.folder, "stop-by")); err != nil || len(by) == 0 {
		t.Error("the runner doesn't know its stop time")
	}
	a.pollAll() // the same job is in each answer until it ends
	if got := phaseOf(k.last(), job1); got != phaseRunning {
		t.Errorf("reported %q", got)
	}
	p.exit <- 0
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	if !p.cleaned {
		t.Error("its cgroup is left")
	}
	if left, _ := os.ReadDir(filepath.Join(a.State, "jobs")); len(left) != 0 {
		t.Error("its folder is left")
	}
	k.set(func() { k.answer.Jobs = nil })
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "exited: done" {
		t.Errorf("reported %q", got)
	}
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "" {
		t.Errorf("reported %q after Krater heard the end", got)
	}
}

func TestAJobStartsOnceEver(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	h.process(job1).exit <- 0
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	k.set(func() { k.answer.Jobs = []assignment{k.job(job1, 0)} })
	h.set(func() { h.started = map[string]*fakeProcess{} })
	for range 2 {
		a.pollAll()
		a.pollAll()
		if got := phaseOf(k.last(), job1); got != "interrupted: this job was on this machine before" || h.process(job1) != nil {
			t.Errorf("%q", got)
		}
		a = againAgent(t, k, h, a.Config, a.State) // nor after a restart
	}
}

func TestAStopComesBeforeNewJobs(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	k.set(func() { k.answer.Stop, k.answer.Jobs = []string{job1, job2}, []assignment{k.job(job2, 1)} })
	a.pollAll()
	if !h.process(job1).stopped {
		t.Error("it isn't stopped")
	}
	if len(a.held(nil)) != 1 {
		t.Error("a job that Krater stopped starts")
	}
	h.process(job1).exit <- ExitInterrupted
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "interrupted: Krater asked" {
		t.Errorf("reported %q", got)
	}
}

func TestAJobKeepsItsGPUsUntilItsProcessesAreGone(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	p := h.process(job1)
	h.set(func() { p.stuck = true })
	p.exit <- ExitStuck
	until(t, "it ended", func() bool { j := a.held(nil)[0]; return j.final() })
	if _, err := os.Stat(filepath.Join(a.State, "jobs", job1, "env.json")); err == nil {
		t.Error("the job's token stays while its process does")
	}
	k.set(func() { k.answer.Jobs = []assignment{k.job(job2, 0)} })
	a.pollAll()
	a.pollAll()
	last := k.last()
	if got := phaseOf(last, job1); got != "interrupted: a process of the job doesn't end" {
		t.Errorf("reported %q", got)
	}
	if got := phaseOf(last, job2); got != "interrupted: a GPU of the job isn't free" {
		t.Errorf("a second job on its GPU: %q", got)
	}
	h.set(func() { p.stuck = false })
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
}

func TestTheMachineIsFreeAtTheStopTimeWithoutKrater(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	now := time.Now()
	k.answer.StopBy = now.Add(20 * time.Minute).Format(time.RFC3339)
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	p := h.process(job1)
	a.enforce(now.Add(16 * time.Minute))
	if p.stopped {
		t.Error("stopped too early")
	}
	a.enforce(now.Add(17 * time.Minute))
	if !p.stopped || p.killed > 0 {
		t.Errorf("3 minutes before the end: stopped %v, killed %d", p.stopped, p.killed)
	}
	h.set(func() { h.started[job2].stuck = true })
	a.enforce(now.Add(20*time.Minute + time.Second))
	until(t, "both are killed", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return p.killed > 0 && h.started[job2].killed > 0 })
}

func TestAStoppedJobGetsNoLongerThanItNeedsToSave(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	a.stop(job1, "Krater asked")
	killed := func() bool { h.mu.Lock(); defer h.mu.Unlock(); return h.started[job1].killed > 0 }
	a.enforce(time.Now().Add(stopLead))
	time.Sleep(20 * time.Millisecond)
	if killed() {
		t.Error("killed while it may save")
	}
	a.enforce(time.Now().Add(stopLead + 31*time.Second)) // hours before the machine is needed
	until(t, "it is killed", killed)
}

func TestAWindowThatClosesNowGivesTimeToSaveOnce(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	m := a.machines[0]
	now := time.Now()
	a.setStopBy(m, now.Add(-time.Minute))
	first := m.over
	if d := first.Sub(now); d < stopLead || d > stopLead+5*time.Second {
		t.Errorf("%s to save", d)
	}
	for i := range 3 { // each answer says "now"
		a.setStopBy(m, now.Add(time.Duration(i)*30*time.Second))
	}
	if !m.over.Equal(first) {
		t.Errorf("each answer gives more time: %s", m.over.Sub(first))
	}
	if by, err := readStopBy(a, job1); err != nil || by.Sub(first).Abs() > time.Second {
		t.Errorf("the runner has %v, %v", by, err)
	}
	// One that was known before gets no more time.
	a.setStopBy(m, now.Add(time.Hour))
	a.setStopBy(m, now.Add(2*time.Minute).Add(time.Hour))
	m.over = now.Add(time.Minute)
	a.setStopBy(m, now.Add(time.Minute-time.Second))
	if m.over.After(now.Add(time.Minute)) {
		t.Errorf("the end moved by %s", m.over.Sub(now)-time.Minute)
	}
	a.setStopBy(m, now.Add(time.Hour))
	if !m.over.Equal(now.Add(time.Hour)) {
		t.Error("a later end isn't taken")
	}
}

func readStopBy(a *Agent, id string) (time.Time, error) {
	data, err := os.ReadFile(filepath.Join(a.State, "jobs", id, "stop-by"))
	if err != nil {
		return time.Time{}, err
	}
	return time.Parse(time.RFC3339, string(data))
}

func TestAMachineWithAWrongClockStopsByKraters(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.header = map[string]string{"Date": time.Now().Add(-2 * time.Hour).UTC().Format(http.TimeFormat)}
	k.answer.StopBy = time.Now().Add(-time.Hour).Format(time.RFC3339) // an hour from Krater's now
	a.pollAll()
	if left := time.Until(a.machines[0].stopBy); left < 59*time.Minute || left > 61*time.Minute {
		t.Errorf("%s left", left)
	}
	// Go compares two times by the monotonic clock only if both have it, and prints that as "m=". With it, a clock that is
	// set while Krater is away moves no deadline.
	if m := a.machines[0]; !strings.Contains(m.over.String(), " m=") {
		t.Errorf("the deadline %s goes by the wall clock", m.over)
	}
	k.header["Date"] = time.Now().Add(-20 * time.Second).UTC().Format(http.TimeFormat)
	a.pollAll()
	if left := time.Until(a.machines[0].stopBy) + time.Hour; left < 18*time.Second || left > 22*time.Second {
		t.Errorf("a clock that is wrong by 20 s: %s", left)
	}
}

func TestAnAnswerThatIsNoAnswerStartsAndStopsNothing(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	k.answer.Jobs, k.answer.Stop = []assignment{k.job(job2, 1)}, []string{job1}
	before := a.machines[0].over
	good := k.answer.StopBy
	for _, c := range []struct {
		status int
		header map[string]string
		raw    string
		stopBy string
		wait   time.Duration
	}{
		{403, nil, "", good, pollEvery},
		{422, nil, "", good, pollRefused},
		{429, map[string]string{"Retry-After": "77"}, "", good, 77 * time.Second},
		{429, nil, "", good, 5 * time.Second},
		{500, nil, "", good, pollEvery},
		{503, nil, "", good, pollEvery},
		{302, map[string]string{"Location": k.URL + "/partner/v1/poll"}, "", good, pollEvery},
		{200, nil, `{"jobs": [`, good, pollEvery},
		{200, nil, "", "", pollEvery},
	} {
		k.set(func() { k.status, k.header, k.raw, k.answer.StopBy = c.status, c.header, c.raw, c.stopBy })
		if wait := a.poll(context.Background(), a.machines[0]); wait != c.wait {
			t.Errorf("%d %q: the next poll in %s, not %s", c.status, c.raw, wait, c.wait)
		}
	}
	k.Close()
	if wait := a.poll(context.Background(), a.machines[0]); wait != pollEvery {
		t.Errorf("without Krater: %s", wait)
	}
	if h.process(job1).stopped || len(a.held(nil)) != 1 || !a.machines[0].over.Equal(before) {
		t.Error("it did something all the same")
	}
}

func TestARefusedMachineAsksSoonAtFirstAndThenSeldom(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	refused := func(want ...time.Duration) {
		t.Helper()
		k.set(func() { k.status = 403 })
		for i, w := range want {
			if wait := a.poll(context.Background(), a.machines[0]); wait != w {
				t.Errorf("refusal %d: the next poll in %s, not %s", i+1, wait, w)
			}
		}
	}
	refused(30*time.Second, time.Minute, 2*time.Minute, 4*time.Minute, pollRefused, pollRefused)
	k.set(func() { k.status = 200 })
	a.pollAll()
	refused(30 * time.Second) // it was let in since
}

func TestAnAssignmentThatIsWrongIsGivenBack(t *testing.T) {
	for want, change := range map[string]func(*assignment){
		"this machine doesn't run boxes":      func(j *assignment) { j.Box = true },
		"there is no image for this machine":  func(j *assignment) { j.SIF = nil },
		"there is no image for this machine ": func(j *assignment) { j.SIF.SHA256 = "../../x" },
		"there is no runner for this machine": func(j *assignment) { j.RunnerSHA256 = "" },
		"the project has no proper id":        func(j *assignment) { j.Project = "../x" },
		"the job's environment is missing":    func(j *assignment) { j.Env = nil },
		"the job's environment is missing ":   func(j *assignment) { j.Env["KRATER_RUNNER_URL"] = "http://krater.test" },
		"the job names no GPU or disk":        func(j *assignment) { j.GPUIndexes = nil },
		"the job names no GPU or disk ":       func(j *assignment) { j.DiskGB = 0 },
		"a GPU of the job isn't free":         func(j *assignment) { j.GPUIndexes = []int{2} },
		"a GPU of the job isn't free ":        func(j *assignment) { j.GPUIndexes = []int{-1} },
		"a GPU of the job isn't free  ":       func(j *assignment) { j.GPUIndexes = []int{0, 0} },
	} {
		k, h := newPollKrater(t), &fakeHost{}
		a := newAgent(t, k, h)
		j := k.job(job1, 0)
		change(&j)
		k.answer.Jobs = []assignment{j}
		a.pollAll()
		a.pollAll()
		if got := phaseOf(k.last(), job1); got != "interrupted: "+strings.TrimSpace(want) {
			t.Errorf("%s: %q", want, got)
		}
		if len(h.started)+len(k.served) != 0 {
			t.Errorf("%s: it was fetched or started", want)
		}
	}
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	k.answer.Jobs[0].ID = "../../../etc"
	a.pollAll()
	if len(a.held(nil)) != 0 {
		t.Error("an id that is a path")
	}
}

func TestPositionsOfGPUsStay(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{gpus: []GPU{gpu(5, "A"), gpu(3, "A"), gpu(7, "B")}}
	a := newAgent(t, k, h)
	if len(a.machines) != 2 {
		t.Fatalf("%d machines for two models", len(a.machines))
	}
	order := func(a *Agent) (out []string) {
		for _, m := range a.machines {
			for _, g := range m.GPUs {
				out = append(out, m.ID+" "+g.UUID)
			}
		}
		return out
	}
	before := order(a)
	// The driver has another order after a boot, and there is one more GPU, which comes last.
	h.gpus = []GPU{gpu(7, "B"), gpu(1, "A"), gpu(3, "A"), gpu(5, "A")}
	b := againAgent(t, k, h, a.Config, a.State)
	after := order(b)
	if len(after) != 4 || !slices.Equal(slices.DeleteFunc(slices.Clone(after), func(s string) bool { return strings.HasSuffix(s, "GPU-1") }), before) {
		t.Errorf("%v became %v", before, after)
	}
	if ids := []string{b.machines[0].ID, b.machines[1].ID}; strings.Contains(strings.Join(ids, ""), "host") || ids[0] == ids[1] {
		t.Errorf("ids %v", ids)
	}
	a.pollAll()
	for _, p := range k.polls { // 1020 GB free, 20 for the machine itself, two machines, and 30 for an image on each GPU
		if want := int64(500 - 30*len(p.GPUs)); p.DiskFreeGB != want {
			t.Errorf("%d GB of disk", p.DiskFreeGB)
		}
	}
}

func TestAGPUThatIsGoneTakesTheMachineOut(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	look := func() pollRequest { a.seenAt = time.Time{}; a.pollAll(); return k.last() }
	h.gpuErr = errors.New("the driver is busy")
	if !look().Available || !look().Available {
		t.Error("out after one or two looks that failed")
	}
	h.gpuErr = nil
	if !look().Available {
		t.Error("not back")
	}
	h.gpus = h.gpus[:1]
	look()
	look()
	if p := look(); p.Available || len(p.GPUs) != 2 {
		t.Errorf("available %v with %d GPUs listed", p.Available, len(p.GPUs))
	}
}

func TestTheDiskThatJobsMayStillUseIsNotFree(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	a.pollAll()
	if got := k.last().DiskFreeGB; got != 960 {
		t.Errorf("%d GB", got)
	}
	waiting := k.job(job2, 1)
	waiting.SIF.SHA256, waiting.SIF.Bytes, waiting.SIF.URL = sha("another image"), 7<<30, ""
	k.set(func() { k.answer.Jobs = []assignment{waiting} })
	a.pollAll()
	a.pollAll()
	if got := k.last().DiskFreeGB; got != 943 {
		t.Errorf("%d GB with an image on its way", got)
	}
}

// What a poll promises is there when the job starts: images that no job needs make room.
func TestThePromisedDiskIsThere(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 61 << 30, used: map[string]int64{}}
	a := newAgent(t, k, h)
	h.images = a.images.Dir
	idle := filepath.Join(a.images.Dir, sha("idle")+".sif")
	_ = os.WriteFile(idle, nil, 0o600)
	_ = os.Truncate(idle, 30<<30) // takes no space here
	a.pollAll()
	promised := k.last().DiskFreeGB
	if promised != 20 { // 41 for a job and its image, which can be as big
		t.Errorf("%d GB", promised)
	}
	job := k.job(job1, 0)
	job.DiskGB = promised
	running(t, a, k, h, job)
	if _, err := os.Stat(idle); err == nil {
		t.Error("the idle image is left, and the job's disk isn't there")
	}
	// Nothing to remove, and another program took the space that the running job may still write.
	a.pollAll()
	for i, c := range []struct {
		free int64
		runs bool
	}{{49, false}, {51, true}} { // 20 for the machine, 20 for job1, 10 for this one
		h.set(func() { h.free = c.free << 30 })
		id := fmt.Sprintf("00000000-0000-0000-0000-0000000000%02d", i)
		k.set(func() { k.answer.Jobs = []assignment{k.job(id, 1)} })
		a.pollAll()
		until(t, "it started or not", func() bool {
			return h.process(id) != nil || slices.ContainsFunc(a.held(nil), func(j agentJob) bool { return j.ID == id && j.gone })
		})
		if (h.process(id) != nil) != c.runs {
			t.Errorf("with %d GB free: runs %v", c.free, !c.runs)
		}
		k.set(func() { k.answer.Jobs = nil })
	}
}

// Another program takes the space after the job was accepted and its image came.
func TestTheDiskIsLookedAtAgainBeforeTheStart(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 100 << 30}
	a := newAgent(t, k, h)
	k.onRunner = func() { h.set(func() { h.free = 25 << 30 }) }
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	a.pollAll()
	k.set(func() { k.answer.Jobs = nil })
	until(t, "it is given back", func() bool { return h.process(job1) != nil || a.held(nil)[0].gone })
	if d := a.held(nil)[0].detail; h.process(job1) != nil || d != "the machine's disk is almost full" {
		t.Errorf("%q", d)
	}
}

func TestWhatJobsMayStillWriteStaysFree(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{"data": 3 << 30, "work": 1 << 30, project1: 2 << 30}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 5
	if got := a.keepFree() >> 30; got != 20 {
		t.Errorf("%d GB without a job", got)
	}
	a.pollAll()
	if got := k.last().DiskFreeGB; got != 930 { // 1000, less a shared folder and an image for each GPU
		t.Errorf("%d GB promised", got)
	}
	running(t, a, k, h, k.job(job1, 0))
	if got := a.keepFree() >> 30; got != 20+10+3 { // its own folders aren't there yet
		t.Errorf("%d GB at the start", got)
	}
	_ = errors.Join(os.Mkdir(filepath.Join(a.State, "jobs", job1, "data"), 0o700), os.Mkdir(filepath.Join(a.State, "jobs", job1, "work"), 0o700))
	if got := a.keepFree() >> 30; got != 20+6+3 {
		t.Errorf("%d GB while it runs", got)
	}
	a.pollAll()
	if got := k.last().DiskFreeGB; got != 950 { // its disk, its project's folder, and one for a new project
		t.Errorf("%d GB promised beside it", got)
	}
}

func TestADriverThatHangsStopsNoPollAndNoStop(t *testing.T) {
	was := lookPatience
	lookPatience = 20 * time.Millisecond
	defer func() { lookPatience = was }()
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	hang := make(chan struct{})
	h.set(func() { h.hang = hang })
	look := func() pollRequest {
		a.mu.Lock()
		a.seenAt = time.Time{}
		a.mu.Unlock()
		a.pollAll()
		return k.last()
	}
	if !look().Available || !look().Available || look().Available {
		t.Error("no answer isn't like a GPU that is away")
	}
	if h.set(func() {}); h.asked != 1 {
		t.Errorf("%d questions wait for the driver", h.asked)
	}
	k.set(func() { k.answer.Stop = []string{job1} })
	a.pollAll()
	if h.process(job1).stopped != true {
		t.Error("Krater's stop doesn't arrive")
	}
	h.set(func() { h.hang = nil })
	close(hang)
	until(t, "the machine is back", func() bool { return look().Available })
}

func TestAnAgentThatStopsDoesntWaitForTheDriver(t *testing.T) {
	was := lookPatience
	lookPatience = time.Minute
	defer func() { lookPatience = was }()
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	hang := make(chan struct{})
	h.set(func() { h.hang = hang })
	a.mu.Lock()
	a.seenAt = time.Time{}
	a.mu.Unlock()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { a.Run(ctx); close(done) }()
	until(t, "the driver is asked", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return h.asked == 1 })
	cancel()
	until(t, "the job is asked to stop", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return h.started[job1].stopped })
	select {
	case <-done:
		t.Error("the test shows nothing: Run didn't wait")
	default:
	}
	close(hang)
	<-done
}

// The runner refuses what this agent writes for it (74) before anything runs.
func TestARunnerThatDoesntKnowThisAgentStopsNewJobs(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	h.process(job1).exit <- ExitMisfit
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if p := k.last(); !p.Available || p.DiskFreeGB != 0 || phaseOf(p, job1) != "interrupted: "+errMisfit.Error() {
		t.Errorf("%+v", p)
	}
	const job3, job4 = "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444"
	// Krater sent job3 before it heard. For job2, which runs, each answer still names the runner that it started with.
	old := k.job(job2, 1)
	old.RunnerSHA256 = sha("AN OLDER RUNNER")
	k.set(func() { k.answer.Jobs = []assignment{old, k.job(job3, 0)} })
	a.pollAll()
	if a.misfit == "" {
		t.Error("a job that runs says that Krater has another runner")
	}
	k.set(func() { k.answer.Jobs = nil })
	a.pollAll()
	if got := phaseOf(k.last(), job3); got != "interrupted: "+errMisfit.Error() {
		t.Errorf("%q", got)
	}
	if h.process(job2).stopped {
		t.Error("a job that runs is stopped")
	}
	h.process(job2).exit <- 0
	until(t, "the other is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	a.pollAll()
	if k.last().Available {
		t.Error("available without a job to protect")
	}
	ask := func() (misfit string) {
		k.set(func() { k.served = nil })
		a.mu.Lock()
		a.servedAt = time.Time{}
		a.mu.Unlock()
		look := a.askForRunner(context.Background())
		if look == nil || a.askForRunner(context.Background()) != nil {
			t.Fatal("not one look at a time")
		}
		<-look
		a.mu.Lock()
		defer a.mu.Unlock()
		return a.misfit
	}
	if ask() != sha("RUNNER") || len(k.served) != 1 {
		t.Errorf("the same runner: %q, asked %d times", a.misfit, len(k.served))
	}
	k.set(func() { k.runner = "NEW RUNNER" })
	if ask() != "" {
		t.Error("another runner doesn't end it")
	}
	if left, _ := filepath.Glob(filepath.Join(a.State, "runners", ".part-*")); len(left) > 0 {
		t.Errorf("left: %v", left)
	}
	a.pollAll()
	if !k.last().Available || k.last().DiskFreeGB == 0 {
		t.Error("not back")
	}
	// An assignment that names another one says the same, also one that waits for its image.
	a.jobs[job3] = &agentJob{ID: job3, machine: a.machines[0], phase: phaseStarting}
	a.dontFit(sha("NEW RUNNER"))
	a.assign(a.machines[0], assignment{ID: job3, RunnerSHA256: sha("THIRD RUNNER")})
	if a.misfit != "" {
		t.Error("a job that waits doesn't say it")
	}
	delete(a.jobs, job3)
	a.dontFit(sha("NEW RUNNER"))
	k.set(func() { k.runner = "THIRD RUNNER" })
	running(t, a, k, h, k.job(job4, 0))
}

func TestAJobsRunnerComesAfterItsImageAndByTheLatestAnswer(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	k.onSIF = func() { k.runner = "NEW RUNNER" } // a deploy
	a.pollAll()
	until(t, "a try with the old checksum", func() bool { k.mu.Lock(); defer k.mu.Unlock(); return len(k.served) >= 3 })
	if h.process(job1) != nil {
		t.Fatal("it runs a runner that Krater doesn't name")
	}
	k.set(func() { k.answer.Jobs[0].RunnerSHA256 = sha("NEW RUNNER") })
	a.pollAll()
	until(t, "it runs", func() bool { return h.process(job1) != nil })
	if text, _ := os.ReadFile(h.process(job1).runner); string(text) != "NEW RUNNER" {
		t.Errorf("runner %q", text)
	}
	if k.served[0] != "/sif" {
		t.Errorf("%v", k.served)
	}
}

func TestARunnerThatNeverFitsGivesTheJobBack(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	k.runner = "EVIL"
	a.pollAll()
	until(t, "it is given back", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "interrupted: the runner isn't what Krater said" {
		t.Errorf("%q", got)
	}
}

// What a job's runner found wrong about files is no doubt about the machine: Krater gives the job to it again.
func TestFilesThatAreWrongAreReplaced(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{project1: 4 << 30}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 3
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	p := h.process(job1)
	if p.spec.Shared != filepath.Join(a.State, "shared", project1) || p.spec.SharedScope != "machine" || p.spec.Limits.SharedBytes != 3<<30 {
		t.Errorf("the shared folder: %+v", p.spec)
	}
	if p.spec.SIFBytes != int64(len(k.image)) || p.spec.SIFSHA256 != sha(k.image) {
		t.Errorf("the image: %+v", p.spec)
	}
	big := filepath.Join(p.spec.Shared, "big")
	_ = os.WriteFile(big, nil, 0o600)
	there := func() bool { _, err := os.Stat(big); return err == nil }
	p.exit <- ExitShared
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	time.Sleep(20 * time.Millisecond)
	if !there() {
		t.Error("the folder went under another job of the project")
	}
	// The project's next job gets the folder when it is empty, and doesn't start before that.
	const job4 = "44444444-4444-4444-8444-444444444444"
	k.set(func() { k.answer.Jobs = []assignment{k.job(job4, 0)} })
	a.pollAll()
	time.Sleep(50 * time.Millisecond)
	a.pollAll()
	if got := phaseOf(k.last(), job4); got != phaseStarting || h.process(job4) != nil || !there() {
		t.Errorf("%q beside a job that has the full folder", got)
	}
	k.set(func() { k.answer.Jobs = nil })
	h.process(job2).exit <- ExitShared
	until(t, "the next job runs", func() bool { return h.process(job4) != nil })
	if there() {
		t.Error("it got the full folder")
	}
	a.pollAll()
	if got := phaseOf(k.last(), job2); got != "interrupted: the project's shared folder on the machine was full. It is emptied when no job uses it" {
		t.Errorf("%q", got)
	}
	h.process(job4).exit <- 0
	until(t, "it is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	a.pollAll()
	const job3 = "33333333-3333-4333-8333-333333333333"
	running(t, a, k, h, k.job(job3, 0))
	h.process(job3).exit <- ExitImage
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if got := phaseOf(k.last(), job3); got != "interrupted: the image on the machine was damaged" || !k.last().Available {
		t.Errorf("%q, available: %v", got, k.last().Available)
	}
}

// A job that is stopped because the folder filled while it ran ends like any other that is stopped (75).
func TestAFolderThatFillsDuringAJobIsEmptied(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 3
	folder := filepath.Join(a.State, "shared", project1)
	file := filepath.Join(folder, "file")
	there := func() bool { _, err := os.Stat(file); return err == nil }
	gone := func(id string) bool {
		return !slices.ContainsFunc(a.held(nil), func(j agentJob) bool { return j.ID == id && !j.gone })
	}
	run := func(used int64, code int, id string) {
		t.Helper()
		running(t, a, k, h, k.job(id, 0))
		_ = os.WriteFile(file, nil, 0o600)
		h.set(func() { h.used[project1] = used })
		h.process(id).exit <- code
		until(t, "it is gone", func() bool { return gone(id) })
	}
	run(3<<30, ExitInterrupted, job1)
	time.Sleep(20 * time.Millisecond)
	if !there() {
		t.Error("emptied at its limit, not over it")
	}
	run(3<<30+1, ExitInterrupted, job2)
	until(t, "the folder is emptied", func() bool { return !there() })

	run(0, ExitShared, "66666666-6666-4666-8666-666666666666") // the runner couldn't count it
	until(t, "the folder is emptied", func() bool { return !there() })

	// One that the jobs beside it make smaller again is given out as it is.
	const job3, job4 = "33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444"
	h.set(func() { h.used[project1] = 0 })
	running(t, a, k, h, k.job(job3, 1))
	run(4<<30, ExitInterrupted, "55555555-5555-4555-8555-555555555555")
	k.set(func() { k.answer.Jobs = []assignment{k.job(job4, 0)} })
	a.pollAll()
	time.Sleep(50 * time.Millisecond)
	if h.process(job4) != nil {
		t.Error("it got the full folder")
	}
	h.set(func() { h.used[project1] = 1 << 30 })
	until(t, "it runs", func() bool { return h.process(job4) != nil })
	if !there() {
		t.Error("the files went under a job")
	}
	// A job that waits can be stopped, and an agent that starts again sees what the old one left.
	h.set(func() { h.used[project1] = 4 << 30 })
	b := againAgent(t, k, h, a.Config, a.State)
	until(t, "the folder is emptied", func() bool { return !there() })
	b.mu.Lock()
	b.full[project1] = true
	b.jobs["x"] = &agentJob{ID: "x", Project: project1, sharesFolder: true, machine: b.machines[0]}
	b.mu.Unlock()
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := b.shareFolder(ctx, &agentJob{Project: project1}); !errors.Is(err, context.Canceled) {
		t.Errorf("%v", err)
	}
	b.mu.Lock()
	delete(b.jobs, "x")
	b.mu.Unlock()
}

// shared_gb was taken away: the folders of before still go, and no job gets one.
func TestOldSharedFoldersGoWithoutTheSetting(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	old := filepath.Join(a.State, "shared", project1)
	_ = os.Mkdir(old, 0o700)
	_ = a.shared.touch(project1)
	long := time.Now().Add(-15 * 24 * time.Hour)
	_ = os.Chtimes(filepath.Join(a.State, "shared-used", project1), long, long)
	running(t, a, k, h, k.job(job1, 0))
	if s := h.process(job1).spec; s.Shared != "" || s.Limits.SharedBytes != 0 {
		t.Errorf("%+v", s)
	}
	h.process(job1).exit <- 0
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	_ = os.Chtimes(filepath.Join(a.State, "shared-used", project1), long, long)
	a.clean()
	if _, err := os.Stat(old); err == nil {
		t.Error("it is left")
	}
}

func TestAStopDuringTheDownloadStartsNothing(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	k.answer.Jobs[0].SIF.URL = "" // none yet
	a.pollAll()
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != phaseStarting {
		t.Errorf("%q during the download", got)
	}
	k.set(func() { k.answer.Jobs, k.answer.Stop = nil, []string{job1} })
	a.pollAll()
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "interrupted: stopped before it ran: Krater asked" || h.process(job1) != nil {
		t.Errorf("%q", got)
	}
	// The stop can also come at the last moment.
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := a.start(ctx, &agentJob{ID: job1, machine: a.machines[0]}, "", "", JobSpec{}); !errors.Is(err, context.Canceled) || len(h.started) > 0 {
		t.Errorf("%v", err)
	}
	// Another one gets its address from a later answer, and says how it ended after a stop.
	k.set(func() {
		k.answer.Stop, k.answer.Jobs = nil, []assignment{k.job(job2, 0)}
		k.answer.Jobs[0].SIF.URL = ""
	})
	a.pollAll()
	running(t, a, k, h, k.job(job2, 0))
	a.stop(job2, "Krater asked")
	h.process(job2).exit <- 3
	until(t, "it is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	a.pollAll()
	if got := phaseOf(k.last(), job2); got != "interrupted: Krater asked" {
		t.Errorf("%q", got)
	}
}

func TestAnAgentThatStartsAgainReportsWhatItFinds(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	h.set(func() { h.left = []string{job1} }) // one whose process doesn't end
	// The first agent is gone: its state stays.
	state := t.TempDir()
	if err := os.CopyFS(state, os.DirFS(a.State)); err != nil {
		t.Fatal(err)
	}
	b := againAgent(t, k, h, a.Config, state)
	until(t, "the other one is gone", func() bool { return b.held(nil)[1].gone })
	h.set(func() { h.started = map[string]*fakeProcess{} })
	b.pollAll()
	first := k.last()
	for _, id := range []string{job1, job2} {
		if got := phaseOf(first, id); got != "interrupted: the machine's agent started again" {
			t.Errorf("%s: %q", id, got)
		}
	}
	for range 3 {
		b.pollAll()
	}
	if phaseOf(k.last(), job1) == "" || phaseOf(k.last(), job2) != "" {
		t.Errorf("%+v", k.last().Jobs)
	}
	if _, err := os.Stat(filepath.Join(state, "jobs", job1, "env.json")); err == nil {
		t.Error("the job's token is left")
	}
	k.set(func() { k.answer.Jobs = []assignment{k.job("44444444-4444-4444-4444-444444444444", 0)} })
	b.pollAll()
	b.pollAll()
	if got := phaseOf(k.last(), "44444444-4444-4444-4444-444444444444"); got != "interrupted: a GPU of the job isn't free" {
		t.Errorf("a job on the GPU of what is left: %q", got)
	}
	// A job on the other GPU runs, while the old one is asked to end again and again.
	const job5 = "55555555-5555-5555-5555-555555555555"
	running(t, b, k, h, k.job(job5, 1))
	h.set(func() { h.ending = nil })
	until(t, "the old one is asked again", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return len(h.ending) > 3 })
	h.set(func() {
		if h.started[job5].killed > 0 || slices.ContainsFunc(h.ending, func(id string) bool { return id != job1 }) {
			t.Errorf("the new job was killed %d times; asked to end: %v", h.started[job5].killed, h.ending)
		}
		h.left = nil
	})
	until(t, "it is gone too", func() bool { return b.held(nil)[0].gone })
}

func TestAnOldJobIsReportedByItsOwnMachine(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{gpus: []GPU{gpu(1, "A"), gpu(2, "B")}}
	a := newAgent(t, k, h)
	for i, m := range a.machines {
		folder := filepath.Join(a.State, "jobs", []string{job1, job2}[i])
		record, _ := json.Marshal(jobRecord{Machine: m.ID})
		_ = errors.Join(os.Mkdir(folder, 0o700), os.WriteFile(filepath.Join(folder, recordFile), record, 0o600))
	}
	b := againAgent(t, k, h, a.Config, a.State)
	for i, m := range b.machines {
		if jobs := b.held(m); len(jobs) != 1 || jobs[0].ID != []string{job1, job2}[i] {
			t.Errorf("machine %d has %+v", i, jobs)
		}
	}
}

func TestThePartnersOwnUseComesFirst(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	pause := filepath.Join(a.State, "pause")
	h.inUse = true
	a.lookAround()
	if h.process(job1).stopped {
		t.Error("someone's use counts though the site didn't ask for that")
	}
	h.inUse = false
	_ = os.WriteFile(pause, nil, 0o600)
	a.lookAround()
	if !h.process(job1).stopped {
		t.Error("a pause doesn't stop the job")
	}
	k.set(func() { k.answer.Jobs = []assignment{k.job(job2, 1)} }) // Krater sent it before it heard
	a.pollAll()
	k.set(func() { k.answer.Jobs = nil })
	a.pollAll()
	if k.last().Available || phaseOf(k.last(), job2) != "interrupted: the machine is not available" {
		t.Errorf("available, or a new job: %+v", k.last())
	}
	_ = os.Remove(pause)
	a.lookAround()
	a.pollAll()
	if !k.last().Available {
		t.Error("not back")
	}
	a.Config.PauseWhenInUse, h.inUse = true, true
	a.lookAround()
	a.pollAll()
	if k.last().Available {
		t.Error("available while someone uses it")
	}
}

func TestAMachineTakesNoJobBeforeItsSandboxHeld(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{proofing: make(chan struct{})}
	a := newAgent(t, k, h)
	a.proven = false
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	a.prove(context.Background())
	a.pollAll()
	if k.last().Available {
		t.Error("available before the test ended")
	}
	a.pollAll()
	if got := phaseOf(k.last(), job1); got != "interrupted: the machine is not available" {
		t.Errorf("%q", got)
	}
	done := func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving }
	close(h.proofing)
	until(t, "the test ended", done)
	k.set(func() { k.answer.Jobs = nil })
	a.pollAll()
	if !k.last().Available {
		t.Error("not available after it")
	}
	if s := h.proofs[0]; len(s.GPUs) != 1 || s.Relay.KeyFile == "" || s.SIF != "" || !slices.Equal(s.SiteNetworks, *a.Config.SiteNetworks) ||
		s.Limits.MemoryBytes > 2<<30 {
		t.Errorf("%+v", s)
	}
	// A hole: out, and no test again for an hour.
	a.proven, h.proof, h.proofing = false, 1, nil
	a.prove(context.Background())
	until(t, "the test ended", done)
	a.prove(context.Background())
	a.pollAll()
	if k.last().Available || len(h.proofs) != 2 {
		t.Errorf("available %v after a hole, %d tests", k.last().Available, len(h.proofs))
	}
}

func TestOnlyAMachineWhoseSandboxHoldsWithAShellSaysSo(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	a.shells = shellProof{}
	done := func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving }
	tests := func() int { h.mu.Lock(); defer h.mu.Unlock(); return h.shellProofs }
	test := func() {
		a.prove(context.Background()) // Krater hears first that no new job should come
		a.pollAll()
		a.prove(context.Background())
		until(t, "the test ended", done)
		a.pollAll()
	}
	a.pollAll()
	if k.last().ShellProven || !k.last().Available {
		t.Errorf("before the test: %+v", k.last())
	}
	// No answer says nothing: again after 10 minutes, and not before.
	h.shellProof = ExitNoRelay
	test()
	test()
	if k.last().ShellProven || !k.last().Available || tests() != 1 {
		t.Errorf("no answer: %+v after %d tests", k.last(), tests())
	}
	a.shells.at, h.shellProof = time.Time{}, 0
	test()
	if !k.last().ShellProven || !k.last().Available || tests() != 2 {
		t.Errorf("it holds: %+v after %d tests", k.last(), tests())
	}
	// A job that finds a hole takes it back with everything else.
	a.doubt()
	a.pollAll()
	if k.last().ShellProven || k.last().Available {
		t.Errorf("after a doubt: %+v", k.last())
	}
	// A hole: the test without a shell runs again, and no new job comes before it passed. If it does, only the shell
	// makes the hole, and other jobs come again. If not, the machine is out.
	for _, plain := range []int{0, 1} {
		a.proven, a.proveAt, a.shells = true, time.Time{}, shellProof{}
		h.set(func() { h.proofs, h.shellProofs, h.proof, h.shellProof = nil, 0, 0, 1 })
		test()
		if k.last().ShellProven || k.last().DiskFreeGB != 0 || tests() != 1 || len(h.proofs) != 0 {
			t.Errorf("after a hole: %+v", k.last())
		}
		h.set(func() { h.proof = plain })
		a.prove(context.Background())
		until(t, "the test without a shell ended", done)
		a.pollAll()
		if k.last().ShellProven || k.last().Available != (plain == 0) || plain == 0 && k.last().DiskFreeGB == 0 || len(h.proofs) != 1 {
			t.Errorf("and the test without a shell ends with %d: %+v after %d tests", plain, k.last(), len(h.proofs))
		}
		test() // and no other one with a shell
		if tests() != 1 {
			t.Errorf("%d tests with a shell", tests())
		}
	}
}

func TestAJobWhoseSandboxFailsTakesTheMachineOut(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	h.process(job1).exit <- ExitUnsafe
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.prove(context.Background())
	a.pollAll()
	if got := phaseOf(k.last(), job1); k.last().Available || got != "interrupted: the machine's sandbox failed its check" {
		t.Errorf("available %v, %q", k.last().Available, got)
	}
	if len(h.proofs) != 0 {
		t.Error("the test runs beside a job")
	}
	h.process(job2).exit <- ExitInterrupted
	until(t, "the other is gone", func() bool { return a.held(nil)[0].gone })
	a.prove(context.Background())
	until(t, "the test ended", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving && a.proven })
}

// 125 is any trouble before the start, such as a disk that is full for a moment.
func TestARunnerThatCantPrepareItsJobHoldsTheNextOnesBack(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 1))
	for i, want := range []time.Duration{10, 20, 40, 60, 60, 10} {
		if i == 5 { // one that got further ends the row
			a.prepared(true)
		}
		id := fmt.Sprintf("00000000-0000-0000-0000-0000000000%02d", i)
		running(t, a, k, h, k.job(id, 0))
		h.process(id).exit <- SetupFailed
		until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
		a.pollAll()
		if p := k.last(); !p.Available || p.DiskFreeGB != 0 || a.misfit != "" || phaseOf(p, id) != "interrupted: the runner couldn't prepare the job on this machine" {
			t.Errorf("%+v, misfit %q", p, a.misfit)
		}
		if left := time.Until(a.heldUntil).Round(time.Minute); left != want*time.Minute {
			t.Errorf("held for %s, not %d minutes", left, want)
		}
		a.mu.Lock()
		a.heldUntil = time.Now()
		a.mu.Unlock()
		a.pollAll()
		if k.last().DiskFreeGB == 0 {
			t.Error("not back")
		}
	}
}

// What a test beside running jobs found: only a hole may end them.
func TestATestThatSaysNothingAboutTheSandboxEndsNoJob(t *testing.T) {
	for _, c := range []struct {
		code  int
		holds bool
		again time.Duration
	}{
		{ExitNoRelay, true, relayAgain},
		{ExitNoInternet, true, relayAgain},
		{ExitNotReady, true, testAgain},
		{ExitUnsafe, false, proveAgain},
		{1, false, proveAgain},
		{137, false, proveAgain},
		{SetupFailed, false, proveAgain},
		{ExitInterrupted, false, proveAgain}, // nobody interrupted it
	} {
		t.Run(fmt.Sprint(c.code), func(t *testing.T) {
			k, h := newPollKrater(t), &fakeHost{proof: c.code}
			a := newAgent(t, k, h)
			running(t, a, k, h, k.job(job1, 0))
			a.relayAway = true
			a.prove(context.Background())
			until(t, "the test ended", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving })
			a.pollAll()
			if p := k.last(); p.Available != c.holds || p.DiskFreeGB != 0 || time.Until(a.proveAt).Round(time.Minute) != c.again {
				t.Errorf("after %d: %+v, again in %s", c.code, p, time.Until(a.proveAt))
			}
		})
	}
	// The limit of time, and a machine whose GPU doesn't answer now.
	k, h := newPollKrater(t), &fakeHost{proofing: make(chan struct{})}
	a := newAgent(t, k, h)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
	defer cancel()
	a.relayAway, a.proving = true, true
	a.runProof(ctx, a.machines[0].GPUs[0].GPUDevice, 0, 0, false, false)
	if !a.proven || !a.relayAway || time.Until(a.proveAt).Round(time.Minute) != testAgain {
		t.Errorf("after the limit: proven %v, again in %s", a.proven, time.Until(a.proveAt))
	}
	a.proveAt, a.machines[0].absent = time.Time{}, 1
	if a.prove(context.Background()); a.proving {
		t.Error("a test with a GPU that doesn't answer")
	}
}

func TestATestThatBeganBeforeADoubtDoesntClearIt(t *testing.T) {
	for name, doubt := range map[string]func(*Agent){"sandbox": (*Agent).doubt, "relay": (*Agent).relayGone} {
		t.Run(name, func(t *testing.T) {
			k, h := newPollKrater(t), &fakeHost{proofing: make(chan struct{})}
			a := newAgent(t, k, h)
			a.relayAway = true
			a.prove(context.Background())
			until(t, "the test runs", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return len(h.proofs) == 1 })
			doubt(a)
			close(h.proofing)
			ended := func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving }
			until(t, "the test ended", ended)
			if a.proven && !a.relayAway {
				t.Errorf("%s: cleared", name)
			}
			a.prove(context.Background())
			until(t, "the next one ended", ended)
			if !a.proven || a.relayAway {
				t.Errorf("%s: not cleared by a test that began later", name)
			}
		})
	}
}

// Two jobs that Krater gave between two polls, and room for one: the first runs.
func TestOfTwoJobsTheFirstGetsTheRoom(t *testing.T) {
	for free, runs := range map[int64]int{39: 1, 41: 2} { // 20 for the machine, 10 for each job
		t.Run(fmt.Sprint(free), func(t *testing.T) {
			k, h := newPollKrater(t), &fakeHost{free: free << 30}
			a := newAgent(t, k, h)
			k.answer.Jobs = []assignment{k.job(job2, 0), k.job(job1, 1)}
			a.pollAll()
			k.set(func() { k.answer.Jobs = nil })
			until(t, "the first runs", func() bool { return h.process(job2) != nil })
			if runs == 2 {
				until(t, "the second runs", func() bool { return h.process(job1) != nil })
				return
			}
			a.pollAll()
			if got := phaseOf(k.last(), job1); got != "interrupted: the machine's disk is almost full" {
				t.Errorf("the second: %q", got)
			}
		})
	}
	// What a poll promises is enough for a job on each GPU, with images and shared folders of their own.
	for _, cached := range []bool{false, true} {
		t.Run(fmt.Sprint("cached ", cached), func(t *testing.T) {
			k, h := newPollKrater(t), &fakeHost{free: 300 << 30}
			a := newAgent(t, k, h)
			a.Config.SharedGB = 7
			first, second := k.job(job1, 0), k.job(job2, 1)
			first.SIF.URL, second.SIF.URL = "", ""
			first.SIF.Bytes, second.SIF.Bytes, second.SIF.SHA256, second.Project = 30<<30, 30<<30, sha("another"), job2
			want := int64(103) // 280, less 14 and 60
			if cached {
				want += 15
				path := filepath.Join(a.images.Dir, first.SIF.SHA256+".sif")
				if err := errors.Join(os.WriteFile(path, nil, 0o600), os.Truncate(path, 30<<30)); err != nil {
					t.Fatal(err)
				}
			}
			a.pollAll()
			each := k.last().DiskFreeGB / 2
			first.DiskGB, second.DiskGB = each, each
			a.mu.Lock()
			a.proveAt = time.Now().Add(time.Hour)
			a.mu.Unlock()
			a.assign(a.machines[0], first)
			a.assign(a.machines[0], second)
			a.mu.Lock()
			for _, j := range a.jobs {
				if j.detail != "" || each != want {
					t.Errorf("cached %v, %d GB each: %s", cached, each, j.detail)
				}
			}
			a.mu.Unlock()
		})
	}
}

func TestAnAccountThatCanBecomeRootTakesTheMachineOut(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{startErr: fmt.Errorf("%w: x", errAccount)}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	a.pollAll()
	k.set(func() { k.answer.Jobs = nil })
	until(t, "it is given back", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if p := k.last(); p.Available || phaseOf(p, job1) != "interrupted: the runner can't be started" {
		t.Errorf("%+v", p)
	}
}

func TestARelayThatIsAwayGivesNoNewJobAndEndsNone(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{proof: ExitNoRelay}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0), k.job(job2, 1))
	h.process(job1).exit <- ExitNoRelay
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	a.pollAll()
	if p := k.last(); !p.Available || p.DiskFreeGB != 0 || phaseOf(p, job1) != "interrupted: the machine has no internet for jobs" {
		t.Errorf("%+v", p)
	}
	// While each GPU has a job, there is no place to ask from. Time alone doesn't say that the relay is back.
	due := func() { a.mu.Lock(); a.proveAt = time.Time{}; a.mu.Unlock(); a.prove(context.Background()) }
	a.mu.Lock()
	a.jobs["x"] = &agentJob{ID: "x", machine: a.machines[0], phase: phaseRunning, gpus: []GPUDevice{a.machines[0].GPUs[0].GPUDevice}}
	a.mu.Unlock()
	due()
	a.pollAll()
	if p := k.last(); len(h.proofs) != 0 || p.DiskFreeGB != 0 || !p.Available {
		t.Errorf("%d tests without a free GPU, %+v", len(h.proofs), p)
	}
	a.mu.Lock()
	delete(a.jobs, "x")
	a.mu.Unlock()
	// With a free one, the test runs beside the other job, from the free GPU's place.
	proofing := make(chan struct{})
	h.set(func() { h.proofing = proofing })
	due()
	until(t, "the test runs", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return len(h.proofs) == 1 })
	if s := h.proofs[0]; s.GPUs[0].UUID != "GPU-1" || s.Relay.Address != "198.18.0.2" {
		t.Errorf("%+v", s)
	}
	const job3 = "33333333-3333-4333-8333-333333333333"
	k.set(func() { k.answer.Jobs = []assignment{k.job(job3, 0)} })
	a.pollAll()
	k.set(func() { k.answer.Jobs = nil })
	a.pollAll()
	if p := k.last(); !p.Available || p.DiskFreeGB != 0 || phaseOf(p, job3) != "interrupted: the machine is not available" {
		t.Errorf("during the test: %+v", p)
	}
	close(proofing)
	proved := func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving }
	until(t, "the test ended", proved)
	a.pollAll()
	if p := k.last(); !p.Available || p.DiskFreeGB != 0 || h.process(job2).stopped {
		t.Errorf("still away: %+v", p)
	}
	h.set(func() { h.proofs, h.proof = nil, 0 })
	due()
	until(t, "the test ended", proved)
	a.pollAll()
	if p := k.last(); !p.Available || p.DiskFreeGB == 0 {
		t.Errorf("back: %+v", p)
	}
	h.set(func() { h.proofs, h.proof = nil, ExitNoRelay })
	a.relayGone()
	h.process(job2).exit <- 0
	until(t, "the other is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	a.pollAll()
	if k.last().Available {
		t.Error("available without the relay, with no job to protect")
	}
	a.prove(context.Background())
	if len(h.proofs) != 0 {
		t.Error("asked again at once")
	}
	for _, code := range []int{ExitNoRelay, 0} {
		h.set(func() { h.proof = code })
		a.mu.Lock()
		a.proveAt = time.Time{}
		a.mu.Unlock()
		a.prove(context.Background())
		until(t, "the test ended", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving })
		a.pollAll()
		if k.last().Available != (code == 0) {
			t.Errorf("available %v after %d", k.last().Available, code)
		}
	}
}

// A relay with two servers: the machine tests each one, and only those that hold carry jobs.
func TestAJobUsesOnlyServersOfTheRelayThatPassedTheEscapeTest(t *testing.T) {
	const job3, second = "33333333-3333-4333-8333-333333333333", "relay2.test:51820"
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	a.Config.Relay.More = []string{second}
	state := func(look func() bool) func() bool {
		return func() bool { a.mu.Lock(); defer a.mu.Unlock(); return look() }
	}
	over := func(id string) []string {
		until(t, "the job runs", func() bool { return h.process(id) != nil })
		r := h.process(id).spec.Relay
		return append([]string{r.Endpoint}, r.More...)
	}
	rest := state(func() bool { return !a.proving })
	round := func() {
		a.pollAll()
		a.prove(context.Background())
		until(t, "no test runs", rest)
	}
	give := func(id string, gpu int, relays []int) {
		job := k.job(id, gpu)
		job.Relays = relays
		k.set(func() { k.answer.Jobs = append(k.answer.Jobs, job) })
		a.pollAll()
	}
	a.mu.Lock()
	a.proven, a.proveAt = false, time.Time{}
	a.mu.Unlock()
	for range 4 { // nothing is turned on: only the first server is ever used
		round()
	}
	if len(h.proofs) != 1 || h.proofs[0].Relay.Endpoint != "relay.test:51820" || len(h.proofs[0].Relay.More) != 0 || k.last().Relays != 2 {
		t.Fatalf("%d tests, %+v", len(h.proofs), k.last())
	}
	give(job1, 0, nil)
	if got := over(job1); !slices.Equal(got, []string{"relay.test:51820"}) {
		t.Errorf("without a word from Krater the job uses %v", got)
	}

	// Turned on, with a second server that doesn't refuse the site. Krater hears of no room before the test begins, the
	// job that runs goes on, and the first server is shown to hold again.
	k.set(func() { k.answer.Relays = []int{1, 0} })
	h.set(func() { h.proofs, h.proof = nil, ExitUnsafe })
	a.pollAll()
	a.prove(context.Background())
	if a.pollAll(); k.last().DiskFreeGB != 0 || !k.last().Available || len(h.proofs) != 0 {
		t.Errorf("before the test: %+v, %d tests", k.last(), len(h.proofs))
	}
	a.prove(context.Background())
	until(t, "the test ended", rest)
	if len(h.proofs) != 1 || h.proofs[0].Relay.Endpoint != second || len(h.proofs[0].Relay.More) != 0 {
		t.Fatalf("%+v", h.proofs)
	}
	h.set(func() { h.proof = 0 })
	round()
	if len(h.proofs) != 2 || h.proofs[1].Relay.Endpoint != "relay.test:51820" || h.process(job1).stopped || !a.proven {
		t.Errorf("after the hole: %+v", h.proofs)
	}
	round()
	if round(); k.last().DiskFreeGB == 0 || len(h.proofs) != 2 {
		t.Errorf("%+v, %d tests", k.last(), len(h.proofs))
	}
	give(job2, 1, []int{1, 0})
	if got := over(job2); !slices.Equal(got, []string{"relay.test:51820"}) {
		t.Errorf("a job uses a server that failed: %v", got)
	}

	// It is set right: at the next test it holds, and jobs use it first.
	h.process(job1).exit <- 0
	until(t, "the first is gone", state(func() bool { return a.jobs[job1].gone }))
	a.mu.Lock()
	a.relays.notBefore = nil
	a.mu.Unlock()
	for range 3 {
		round()
	}
	give(job3, 0, []int{1, 0})
	if got := over(job3); !slices.Equal(got, []string{second, "relay.test:51820"}) {
		t.Errorf("the job uses %v", got)
	}
}

func TestWhenTheRelaysFirstServerIsAwayTheOtherIsTried(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{proof: ExitNoRelay}
	a := newAgent(t, k, h)
	a.Config.Relay.More = []string{"relay2.test:51820"}
	a.proven, a.relays.order = false, []int{0, 1}
	for n, want := range []string{"relay.test:51820", "relay2.test:51820", "relay.test:51820"} {
		a.mu.Lock()
		a.proveAt = time.Time{}
		a.mu.Unlock()
		if n == 2 {
			h.set(func() { h.proof = 0 })
		}
		a.prove(context.Background())
		until(t, "the test ended", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving })
		if got := h.proofs[len(h.proofs)-1].Relay.Endpoint; len(h.proofs) != n+1 || got != want {
			t.Errorf("test %d went over %s", n, got)
		}
	}
	if !a.proven || a.relayAway {
		t.Error("the machine takes no job, and the relay answers")
	}
}

func TestAPauseEndsTheEscapeTest(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{proofing: make(chan struct{})}
	a := newAgent(t, k, h)
	a.proven = false
	a.prove(context.Background())
	a.setBusy("the machine is paused")
	until(t, "the test ended", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return !a.proving })
	if a.proven {
		t.Error("proven by a test that didn't end")
	}
}

func TestKratersPollHasSixteenJobsAtMost(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	for i := range 20 {
		id := fmt.Sprintf("00000000-0000-0000-0000-0000000000%02d", i)
		a.jobs[id] = &agentJob{ID: id, machine: a.machines[0], phase: phaseInterrupted, gone: i != 19}
	}
	a.pollAll()
	if p := k.last(); len(p.Jobs) != 16 || p.Jobs[0].ID != "00000000-0000-0000-0000-000000000019" {
		t.Errorf("%d jobs, first %v", len(p.Jobs), p.Jobs[0])
	}
	a.pollAll()
	if p := k.last(); len(p.Jobs) != 5 {
		t.Errorf("%d jobs after Krater heard of 15 that they ended", len(p.Jobs))
	}
	a.mu.Lock()
	clear(a.jobs)
	a.mu.Unlock()
}

func TestAnAgentThatStopsSavesItsJobsAndTellsKrater(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	ctx, cancel := context.WithCancel(context.Background())
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	done := make(chan struct{})
	go func() { a.Run(ctx); a.Shutdown(); close(done) }()
	until(t, "it runs", func() bool { return h.process(job1) != nil })
	k.set(func() { k.answer.Jobs = nil })
	cancel()
	p := h.process(job1)
	until(t, "it is asked to stop", func() bool { h.mu.Lock(); defer h.mu.Unlock(); return p.stopped })
	select {
	case <-done:
		t.Fatal("the agent ended before its job")
	case <-time.After(200 * time.Millisecond):
	}
	p.exit <- ExitInterrupted
	<-done
	if last := k.last(); last.Available || phaseOf(last, job1) != "interrupted: the agent stops" {
		t.Errorf("%+v", last)
	}
}

func TestTheLogHasNoSecret(t *testing.T) {
	var said bytes.Buffer
	log.SetOutput(&said)
	defer log.SetOutput(os.Stderr)
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	h.process(job1).exit <- 1
	until(t, "it is gone", func() bool { return a.held(nil)[0].gone })
	second := k.job(job2, 0)
	second.SIF.URL = "https://127.0.0.1:1/sif?secret-signature" // nobody there
	second.SIF.SHA256 = sha("another")
	k.set(func() { k.answer.Jobs = []assignment{second} })
	a.pollAll()
	time.Sleep(100 * time.Millisecond)
	k.set(func() { k.raw = `{"env": "` + jobToken + `"` })
	a.pollAll()
	a.stop(job2, "enough")
	until(t, "it is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	k.set(func() { k.status, k.raw = 422, "evil \x1b[2J" })
	a.machines[0].fails = 0
	a.pollAll()
	if !strings.Contains(said.String(), "evil [2J") {
		t.Error("what Krater says is logged as it is, or not at all")
	}
	k.Close()
	a.machines[0].fails = 0
	a.pollAll()
	text := said.String()
	if !strings.Contains(text, "Krater doesn't answer") {
		t.Error("nothing about Krater")
	}
	for _, secret := range []string{jobToken, siteToken, a.machines[0].token, "secret-signature", "/partner/v1/poll"} {
		if strings.Contains(text, secret) {
			t.Errorf("%s is in the log:\n%s", secret, text)
		}
	}
	if !strings.Contains(text, "the runner said this") {
		t.Error("a runner that failed left no word")
	}
	_ = filepath.WalkDir(a.State, func(path string, d os.DirEntry, _ error) error {
		if data, _ := os.ReadFile(path); bytes.Contains(data, []byte("secret-signature")) || bytes.Contains(data, []byte(jobToken)) {
			t.Errorf("a secret is left in %s", path)
		}
		return nil
	})
}

func TestARunnerInUseIsNotRemoved(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.job(job1, 0))
	used := h.process(job1).runner
	old := filepath.Join(filepath.Dir(used), "old")
	fresh := filepath.Join(filepath.Dir(used), "fresh")
	_, _ = os.WriteFile(old, nil, 0o600), os.WriteFile(fresh, nil, 0o600)
	long := time.Now().Add(-30 * 24 * time.Hour)
	_, _ = os.Chtimes(old, long, long), os.Chtimes(used, long, long)
	a.clean()
	for path, want := range map[string]bool{used: true, old: false, fresh: true} {
		if _, err := os.Stat(path); (err == nil) != want {
			t.Errorf("%s: %v", filepath.Base(path), err)
		}
	}
}

func TestRelayKeys(t *testing.T) {
	// The pair of RFC 7748, section 6.1.
	public, err := relayPublic("dwdtCnMYpX08FsFyUbJmRd9ML4frwJkqsXf7pR25LCo=")
	if err != nil || public != "hSDwCYkwp1R0i33ctD73Wg2/Og0mOBr066SpjqqbTmo=" {
		t.Errorf("%s, %v", public, err)
	}
	dir := t.TempDir()
	first, err := relayKeys(dir, 1)
	if err != nil {
		t.Fatal(err)
	}
	more, err := relayKeys(dir, 3)
	if err != nil || len(more) != 3 || more[0] != first[0] || more[1].Public == more[2].Public {
		t.Errorf("%v, %v", more, err)
	}
	info, err := os.Stat(first[0].File)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Errorf("%v, %v", info.Mode(), err)
	}
	_ = os.WriteFile(first[0].File, []byte("broken"), 0o600)
	if _, err := relayKeys(dir, 1); err == nil || strings.Contains(err.Error(), "broken") {
		t.Errorf("a broken key: %v", err)
	}
}

func TestEachGPUNeedsAPlaceAtTheRelay(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	a.Config.Relay.Addresses = a.Config.Relay.Addresses[:1]
	if err := a.Setup(); err == nil || !strings.Contains(err.Error(), "relay.addresses") {
		t.Errorf("%v", err)
	}
	a.Config.GPUs = []string{"GPU-2"} // one is enough then
	if err := a.Setup(); err != nil || a.places() != 1 {
		t.Errorf("%v", err)
	}
	a.Config.GPUs = []string{"GPU-9"}
	if err := a.Setup(); err == nil {
		t.Error("a GPU that isn't there")
	}
}

func TestAWrongAgentConfigurationIsRefused(t *testing.T) {
	if _, err := parseAgentConfig([]byte(goodAgentConfig)); err != nil {
		t.Fatal(err)
	}
	change := func(field, value string) string {
		var all map[string]json.RawMessage
		_ = json.Unmarshal([]byte(goodAgentConfig), &all)
		if delete(all, field); value != "" {
			all[field] = json.RawMessage(value)
		}
		out, _ := json.Marshal(all)
		return string(out)
	}
	relay := `{"endpoint": "r:1", "public_key": "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", "addresses": ["198.18.0.2"]}`
	for _, c := range []struct{ field, value, want string }{
		{"krater_url", `"http://krater.test"`, "krater_url"},
		{"krater_url", `"https://me:pass@krater.test"`, "krater_url"},
		{"site_networks", "", "site_networks"},
		{"site_networks", `["nonsense"]`, "nonsense"},
		{"echo_url", "", "echo_url"},
		{"echo_url", `"http://echo.test"`, "echo_url"},
		{"relay", "", "relay.endpoint"},
		{"relay", strings.Replace(relay, "r:1", "r", 1), "relay.endpoint"},
		{"relay", strings.Replace(relay, "AQAA", "", 1), "relay.public_key"},
		{"relay", strings.Replace(relay, "198.18.0.2", "10.0.0.2", 1), "relay.addresses"},
		{"relay", strings.Replace(relay, "198.18.0.2", "198.18.0.1", 1), "the relay's own address"},
		{"relay", strings.Replace(relay, "198.18.0.2", "198.19.0.2", 1), "which the machines of a cluster use"},
		{"relay", strings.Replace(relay, `"198.18.0.2"`, `"198.18.0.2", "198.18.0.2"`, 1), "relay.addresses"},
		{"relay", strings.Replace(relay, `"198.18.0.2"`, "", 1), "relay.addresses"},
		{"relay", strings.Replace(relay, `"r:1"`, `"r:1", "more_endpoints": ["s"]`, 1), "relay.more_endpoints"},
		{"relay", strings.Replace(relay, `"r:1"`, `"r:1", "more_endpoints": ["r:1"]`, 1), "relay.more_endpoints"},
		{"relay", strings.Replace(relay, `"r:1"`, `"r:1", "more_endpoints": ["s:1", "s:1"]`, 1), "relay.more_endpoints"},
		{"relay", strings.Replace(relay, `"r:1"`, `"r:1", "more_endpoints": ["s:1", "s:2", "s:3", "s:4"]`, 1), "relay.more_endpoints"},
		{"reserve_disk_gb", "0", "too small"},
		{"reserve_disc_gb", "50", "unknown field"},
		{"shared_gb", "-1", "shared_gb"},
		{"shared_keep_days", "0", "shared_keep_days"},
	} {
		if _, err := parseAgentConfig([]byte(change(c.field, c.value))); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s = %s: %v", c.field, c.value, err)
		}
	}
	if _, err := parseAgentConfig([]byte(change("site_networks", "[]"))); err != nil {
		t.Errorf("an empty list on purpose: %v", err)
	}
}

func TestATokenThatOthersCanReadIsRefused(t *testing.T) {
	path := filepath.Join(t.TempDir(), "token")
	_ = os.WriteFile(path, []byte(siteToken+"\n"), 0o600)
	if token, err := readToken(path, false); err != nil || token != siteToken {
		t.Errorf("%v", err)
	}
	_ = os.Chmod(path, 0o640)
	if _, err := readToken(path, false); err == nil {
		t.Error("others can read it")
	}
	if _, err := readToken(path, true); err != nil { // the mode of a systemd credential
		t.Error(err)
	}
	_ = os.Chmod(path, 0o644)
	if _, err := readToken(path, true); err == nil {
		t.Error("everyone can read the credential")
	}
	_ = os.Chmod(path, 0o600)
	_ = os.WriteFile(path, []byte("two words"), 0o600)
	if _, err := readToken(path, false); err == nil || strings.Contains(err.Error(), "words") {
		t.Errorf("%v", err)
	}
}
