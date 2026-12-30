package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// testMachine is this machine with two stand-in GPUs, and with the runner API of a test server that has no TLS.
type testMachine struct {
	*linuxHost
	krater string
	dead   *atomic.Bool // its agent does nothing more about its jobs, although the test's program goes on
}

type mortalProcess struct {
	jobProcess
	dead *atomic.Bool
}

func (p mortalProcess) Wait() int {
	code := p.jobProcess.Wait()
	if p.dead.Load() {
		select {}
	}
	return code
}

func (h testMachine) GPUs() ([]GPU, string, error) {
	return []GPU{{GPUDevice{UUID: "GPU-a", Minor: 0}, "A", 24576}, {GPUDevice{UUID: "GPU-b", Minor: 1}, "A", 24576}}, "12.8", nil
}

func (h testMachine) Start(id, folder, runner string, spec JobSpec) (jobProcess, error) {
	path, env := filepath.Join(folder, "env.json"), map[string]string{}
	data, err := os.ReadFile(path)
	if err == nil {
		err = json.Unmarshal(data, &env)
	}
	if err != nil {
		return nil, err
	}
	env["KRATER_RUNNER_URL"] = h.krater
	data, _ = json.Marshal(env)
	if err := os.WriteFile(path, data, 0o600); err != nil {
		return nil, err
	}
	p, err := h.linuxHost.Start(id, folder, runner, spec)
	if err != nil {
		return nil, err
	}
	return mortalProcess{p, h.dead}, nil
}

// realAgent is an agent with this machine's cgroups, sandbox and relay, whose runner is this program.
type realAgent struct {
	*Agent
	k *pollKrater
	f *fakeKrater
}

func newRealAgent(t *testing.T, f *fakeKrater, change func(*AgentConfig)) *realAgent {
	t.Helper()
	j := newHostJob(t, f) // for its checks, its folder and its spec
	if os.Getenv("KRATER_TEST_GPU") != "1" {
		t.Skip("this needs the stand-in GPUs")
	}
	image, err := os.ReadFile(j.spec.SIF)
	if err != nil {
		t.Fatal(err)
	}
	exe, err := os.ReadFile("/proc/self/exe")
	if err != nil {
		t.Fatal(err)
	}
	k := newPollKrater(t)
	k.runner, k.image = string(exe), string(image)
	state := filepath.Join(j.folder, "agent")
	c, err := parseAgentConfig([]byte(goodAgentConfig))
	if err != nil {
		t.Fatal(err)
	}
	c.KraterURL, c.EchoURL, c.Resolvers = k.URL, "tcp://44.30.0.3:8000", j.spec.Resolvers
	c.SiteNetworks, c.ReserveMemoryGB, c.ReserveDiskGB, c.ProcessesPerGPU = &[]string{}, 1, 1, 256
	c.Relay = RelayConfig{Endpoint: j.spec.Relay.Endpoint, PublicKey: j.spec.Relay.PublicKey, Addresses: []string{j.spec.Relay.Address, "198.18.0.3"}}
	if change != nil {
		change(c)
	}
	// The relay knows one key: the first place's.
	key, err := os.ReadFile(j.spec.Relay.KeyFile)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(filepath.Join(state, "relay"), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(state, "relay", "0.key"), key, 0o600); err != nil {
		t.Fatal(err)
	}
	r := &realAgent{k: k, f: f}
	r.Agent = r.again(t, c, state)
	return r
}

func (r *realAgent) again(t *testing.T, c *AgentConfig, state string) *Agent {
	t.Helper()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	host := testMachine{&linuxHost{config: c, state: state, exe: exe, service: testService}, r.f.server.URL, &atomic.Bool{}}
	a := &Agent{Config: c, Token: siteToken, State: state, HTTP: r.k.Client(), Host: host}
	if err := a.Setup(); err != nil {
		t.Fatal(err)
	}
	return a
}

// start runs the agent as the service does. The returned function is the service's stop.
func (r *realAgent) start(t *testing.T) (stop func()) {
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { r.Run(ctx); r.Shutdown(); close(done) }()
	stop = func() { cancel(); <-done }
	t.Cleanup(stop)
	return stop
}

func within(t *testing.T, long time.Duration, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(long); !ok(); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("not in %s: %s", long, what)
		}
	}
}

func (r *realAgent) assign(jobs ...assignment) {
	for i := range jobs {
		jobs[i].Env["KRATER_JOB_TOKEN"], jobs[i].DiskGB = r.f.token, 1
	}
	r.k.set(func() { r.k.answer.PollSeconds, r.k.answer.Jobs = 5, jobs })
	r.wake()
}

func (r *realAgent) told(id, phase string) func() bool {
	return func() bool { return strings.HasPrefix(phaseOf(r.k.last(), id), phase) }
}

func (r *realAgent) nothingLeft(t *testing.T, id string) {
	t.Helper()
	within(t, time.Minute, "Krater forgets it", func() bool { return phaseOf(r.k.last(), id) == "" })
	for _, path := range []string{filepath.Join(r.State, "jobs", id), string(testService.child(jobCgroupPrefix + id))} {
		if _, err := os.Lstat(path); err == nil {
			t.Errorf("%s is still there", path)
		}
	}
}

// stops runs a job, ends it, and sees that what it saved at the end arrived.
func (r *realAgent) stops(t *testing.T, id string, end func()) {
	t.Helper()
	f := r.f
	f.mu.Lock()
	f.command = `trap 'echo last > $KRATER_CHECKPOINT_DIR/last.txt; exit 3' TERM; echo ready > $KRATER_CHECKPOINT_DIR/ready.txt; while :; do sleep 0.2; done`
	f.syncSeconds, f.objects = 1, map[string][]byte{}
	f.mu.Unlock()
	r.assign(r.k.job(id, 0))
	within(t, time.Minute, "it runs", func() bool { return string(f.object("checkpoints/ready.txt")) == "ready\n" })
	end()
	within(t, time.Minute, "it is given back", r.told(id, "interrupted"))
	if string(f.object("checkpoints/last.txt")) != "last\n" {
		t.Errorf("%s: what it saved at the stop isn't stored", id)
	}
}

// From the escape test to the last report, with the real sandbox and relay: one job ends by itself, Krater stops a
// second one, and a third one runs when the service stops.
func TestSandboxTheAgentRunsJobs(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "echo $CUDA_VISIBLE_DEVICES; exit 0"
	r := newRealAgent(t, f, nil)
	r.shells.passed = true // that test has its own; this Krater gives jobs while it runs, which the real one doesn't
	stop := r.start(t)
	within(t, 2*time.Minute, "the machine is available", func() bool { return len(r.k.seen()) > 0 && r.k.last().Available })

	r.assign(r.k.job(job1, 0))
	within(t, time.Minute, "it ran", r.told(job1, "exited: done"))
	f.mu.Lock()
	codes := len(f.exitCodes)
	f.mu.Unlock()
	if codes != 1 {
		t.Errorf("Krater got %d exit codes", codes)
	}
	r.assign()
	r.nothingLeft(t, job1)

	r.stops(t, job2, func() { r.k.set(func() { r.k.answer.Stop = []string{job2} }); r.wake() })
	r.assign()
	r.k.set(func() { r.k.answer.Stop = nil })
	r.nothingLeft(t, job2)

	const job3 = "44444444-4444-4444-4444-444444444444"
	r.stops(t, job3, stop)
	if last := r.k.last(); last.Available || !strings.Contains(phaseOf(last, job3), "the agent stops") {
		t.Errorf("the last report of a stopped service is %+v", last)
	}
}

// With real Apptainer: Krater names each file with its right sha256 here, as someone who can change its storage and its
// database would do. The machine runs only what a key in its own configuration signed.
func TestSandboxRunsOnlyImagesOfATrustedKey(t *testing.T) {
	old, oldFile := newImageKey(t)
	current, currentFile := newImageKey(t)
	_, otherFile := newImageKey(t)
	f := newFakeKrater(t)
	f.command = "exit 0"
	r := newRealAgent(t, f, func(c *AgentConfig) { c.ImageKeys = []imageKey{current, old} }) // as after a rotation
	r.proven = true
	r.start(t)
	plain, folder := r.k.image, t.TempDir()
	signed := func(key string) string {
		path := filepath.Join(folder, "image.sif")
		if err := os.WriteFile(path, []byte(plain), 0o600); err != nil {
			t.Fatal(err)
		}
		cmd := exec.Command(apptainerPath, "sign", "--key", key, path)
		cmd.Env = []string{"PATH=/usr/bin:/bin", "HOME=" + folder}
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%v: %s", err, out)
		}
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	good := signed(currentFile)
	changed := []byte(good)
	changed[len(plain)/2] ^= 1 // in the file system, which is most of the file
	for i, c := range []struct {
		name, image string
		runs        bool
	}{
		{"unsigned", plain, false},
		{"changed", string(changed), false},
		{"signed with another key", signed(otherFile), false},
		{"signed with the current key", good, true},
		{"signed with the key from before the rotation", signed(oldFile), true},
	} {
		t.Run(c.name, func(t *testing.T) {
			f.mu.Lock()
			f.exitCodes = nil
			f.mu.Unlock()
			r.k.set(func() { r.k.image = c.image })
			id := fmt.Sprintf("8888888%d-8888-4888-8888-888888888888", i)
			r.assign(r.k.job(id, 0))
			var got pollJob
			within(t, 2*time.Minute, "it ends", func() bool {
				for _, j := range r.k.last().Jobs {
					if j.ID == id && (j.Phase == phaseExited || j.Phase == phaseInterrupted) {
						got = j
						return true
					}
				}
				return false
			})
			f.mu.Lock()
			codes := len(f.exitCodes)
			f.mu.Unlock()
			if (got.Phase == phaseExited) != c.runs || got.ImageUnverified == c.runs || (codes == 1) != c.runs {
				t.Errorf("%s: %s, unverified: %v, %d commands ended", got.Phase, *got.Detail, got.ImageUnverified, codes)
			}
			r.assign()
			r.nothingLeft(t, id)
		})
	}
}

// An agent that died leaves its job's processes in the service's cgroup. The next agent ends them before it says so.
func TestSandboxAnAgentThatStartsAgainEndsWhatRuns(t *testing.T) {
	f := newFakeKrater(t)
	f.command, f.syncSeconds = "echo ready > $KRATER_CHECKPOINT_DIR/ready.txt; trap '' TERM; while :; do sleep 0.2; done", 1
	r := newRealAgent(t, f, nil)
	r.proven = true
	r.assign(r.k.job(job1, 0))
	r.pollAll()
	within(t, time.Minute, "it runs", func() bool { return string(f.object("checkpoints/ready.txt")) == "ready\n" })
	job := testService.child(jobCgroupPrefix + job1)
	pids, err := job.child("box").pids()
	if err != nil || len(pids) == 0 {
		t.Fatalf("processes %v, %v", pids, err)
	}

	r.Host.(testMachine).dead.Store(true)
	next := r.again(t, r.Config, r.State)
	if _, err := os.Lstat(string(job)); err == nil {
		t.Error("the old job still has a cgroup")
	}
	next.proven = true
	r.assign()
	within(t, time.Minute, "its folder is gone", func() bool { _, err := os.Lstat(filepath.Join(r.State, "jobs", job1)); return err != nil })
	next.pollAll()
	if got := phaseOf(r.k.last(), job1); got != "interrupted: the machine's agent started again" {
		t.Errorf("Krater heard %q", got)
	}
}

// Asking an old job's processes to end again must not touch a new job beside them.
func TestSandboxTheAgentEndsOneOldJobOnly(t *testing.T) {
	r := newRealAgent(t, newFakeKrater(t), nil)
	host := r.Host.(testMachine).linuxHost
	const old, fresh = "66666666-6666-4666-8666-666666666666", "77777777-7777-4777-8777-777777777777"
	var running []*hostProcess
	for _, id := range []string{old, fresh} {
		p, err := host.start(jobCgroupPrefix+id, t.TempDir(), r.spec([]GPUDevice{r.machines[0].GPUs[0].GPUDevice}, 1<<30, nil), exec.Command("sleep", "1000"))
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = p.Kill(); p.Clean() })
		running = append(running, p)
	}
	ended := make(chan int, 1)
	go func() { ended <- running[0].Wait() }() // a process that nobody waits for stays in its cgroup
	if !host.EndOld(old) || !host.EndOld("33333333-3333-4333-8333-333333333333") {
		t.Error("it isn't gone")
	}
	if code := <-ended; code == 0 {
		t.Error("the old one ended by itself")
	}
	if _, err := os.Lstat(string(running[0].cgroup)); err == nil {
		t.Error("its cgroup is left")
	}
	if pids, err := running[1].cgroup.child("runner").pids(); err != nil || len(pids) != 1 {
		t.Errorf("the other one: %v, %v", pids, err)
	}
}

// Two that end a job at once: the second one's cgroup goes away while it waits for the processes to end.
func TestACgroupThatGoesAwayMeanwhileHasEnded(t *testing.T) {
	c := cgroup(t.TempDir()).child("job")
	must(t, os.Mkdir(string(c), 0o755))
	must(t, c.write("cgroup.events", "populated 1\n"))
	must(t, os.Chmod(filepath.Join(string(c), "cgroup.events"), 0o644))
	time.AfterFunc(50*time.Millisecond, func() { _ = os.RemoveAll(string(c)) })
	began := time.Now()
	if err := c.kill(3 * time.Second); err != nil || time.Since(began) > 2*time.Second {
		t.Errorf("%v after %s", err, time.Since(began))
	}
}

// The real escape test decides: here the echo's address is one that a job must not reach, the relay doesn't know this
// machine, or the network rules can't be made.
func TestSandboxAMachineThatFailsTheEscapeTestTakesNoJobs(t *testing.T) {
	for name, c := range map[string]struct {
		change func(*AgentConfig)
		want   int
	}{
		"holds":                  {nil, 0},
		"no answer from outside": {func(c *AgentConfig) { c.EchoURL = "tcp://10.77.0.2:8000" }, ExitNoInternet},
		"no relay":               {func(c *AgentConfig) { c.Relay.PublicKey = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=" }, ExitNoRelay},
		"no internet":            {func(c *AgentConfig) { c.EchoURL = "tcp://44.30.0.3:1" }, ExitNoRelay},
		"no rules":               {func(c *AgentConfig) { c.SiteNetworks = &[]string{"nonsense"} }, ExitUnsafe},
	} {
		t.Run(name, func(t *testing.T) {
			r := newRealAgent(t, newFakeKrater(t), c.change)
			folder := filepath.Join(r.State, "check")
			if err := os.Mkdir(folder, 0o700); err != nil {
				t.Fatal(err)
			}
			if got := r.Host.Prove(context.Background(), folder, r.spec([]GPUDevice{r.machines[0].GPUs[0].GPUDevice}, 1<<30, nil), false); got != c.want {
				t.Fatalf("the escape test ended with %d, not %d", got, c.want)
			}
			_ = os.RemoveAll(folder)
			r.shells = shellProof{}
			r.start(t)
			within(t, 2*time.Minute, "the test ran", func() bool {
				r.mu.Lock()
				defer r.mu.Unlock()
				return !r.proving && (r.proven || !r.proveAt.IsZero())
			})
			if report, _ := r.request(r.machines[0]); report.Available != (c.want == 0) {
				t.Errorf("available: %v", report.Available)
			}
			if c.want == 0 {
				within(t, 2*time.Minute, "the test with a shell ran, and it holds too", func() bool {
					r.pollAll()
					report, _ := r.request(r.machines[0])
					return report.ShellProven
				})
			}
			if _, err := os.Lstat(string(testService.child(proveCgroup))); err == nil {
				t.Error("the escape test left its cgroup")
			}
		})
	}
}

func TestTheDriversListIsRead(t *testing.T) {
	gpu := func(uuid, minor, memory string) string {
		return `<gpu id="0"><product_name>NVIDIA A</product_name><uuid>` + uuid + `</uuid><minor_number>` + minor +
			`</minor_number><fb_memory_usage><total>` + memory + `</total><used>1 MiB</used></fb_memory_usage><bar1_memory_usage><total>256 MiB</total></bar1_memory_usage></gpu>`
	}
	list := func(cuda string, gpus ...string) []byte {
		return []byte(`<?xml version="1.0" ?><!DOCTYPE nvidia_smi_log SYSTEM "nvsmi_device_v12.dtd"><nvidia_smi_log><driver_version>580.1</driver_version><cuda_version>` +
			cuda + `</cuda_version>` + strings.Join(gpus, "") + `</nvidia_smi_log>`)
	}
	got, cuda, err := parseSMI(list("12.8", gpu("GPU-1", "1", "24576 MiB"), gpu("GPU-0", "0", "24564 MiB")))
	if err != nil || cuda != "12.8" || len(got) != 2 || got[0] != (GPU{GPUDevice{UUID: "GPU-1", Minor: 1}, "NVIDIA A", 24576}) || got[1].Minor != 0 {
		t.Errorf("%+v, CUDA %q, %v", got, cuda, err)
	}
	if _, cuda, err := parseSMI(list("Not Found", gpu("GPU-1", "1", "24576 MiB"))); err != nil || cuda != "" {
		t.Errorf("CUDA %q, %v", cuda, err)
	}
	for _, bad := range [][]byte{[]byte("no xml"), list("12.8", gpu("GPU-1", "N/A", "1 MiB")), list("12.8", gpu("GPU-1", "1", "N/A")), list("12.8", gpu("MIG-1", "1", "1 MiB"))} {
		if got, _, err := parseSMI(bad); err == nil {
			t.Errorf("%s gave %v", bad, got)
		}
	}
}

// The groups of the process are looked at before each job and each escape test, not only when the agent starts.
func TestAnAccountThatCanBecomeRootStartsNoJob(t *testing.T) {
	defer func(old string) { ownStatus = old }(ownStatus)
	ownStatus = filepath.Join(t.TempDir(), "status")
	if err := os.WriteFile(ownStatus, []byte("Uid:\t9\t9\t9\t9\nGid:\t9\t9\t9\t9\nGroups:\t9 27\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	h := &linuxHost{service: cgroup(t.TempDir()), state: t.TempDir(), exe: "/bin/true", config: &AgentConfig{}}
	_ = os.Mkdir(filepath.Join(h.state, "runners"), 0o700)
	marker := filepath.Join(t.TempDir(), "ran")
	if _, err := h.start("job-x", t.TempDir(), JobSpec{}, exec.Command("/bin/touch", marker)); !errors.Is(err, errAccount) {
		t.Errorf("a job: %v", err)
	}
	if code := h.Prove(context.Background(), t.TempDir(), JobSpec{}, false); code != ExitUnsafe {
		t.Errorf("an escape test: %d", code)
	}
	if _, err := os.Lstat(marker); err == nil {
		t.Error("it ran")
	}
}

func TestAnAccountThatCanBecomeRootIsRefused(t *testing.T) {
	names := map[string]string{"900": "krater", "27": "sudo", "44": "video"}
	status := func(uid, gid, groups string) string {
		return "Name:\tx\nUid:\t" + uid + "\nGid:\t" + gid + "\nGroups:\t" + groups + " \nNoNewPrivs:\t1\n"
	}
	const uid, gid = "995\t995\t995\t995", "900\t900\t900\t900"
	for _, c := range []struct {
		status string
		listed []string
		want   string
	}{
		{status(uid, gid, "900"), []string{"900"}, ""},
		{status(uid, gid, ""), nil, ""},
		{status("0\t0\t0\t0", gid, "900"), nil, "runs as root"},
		{status("995\t995\t0\t995", gid, "900"), nil, "runs as root"},
		{status(uid, "0\t0\t0\t0", ""), nil, "in the group 0"},
		{status(uid, "27\t27\t27\t27", "27"), nil, "in the group 27 sudo"},
		{status(uid, gid, "27 900"), nil, "in the group 27 sudo"},
		{status(uid, gid, "0 900"), nil, "in the group 0"},
		{status(uid, gid, "44 900"), nil, "in the group 44 video besides its own"},
		{status(uid, gid, "999 900"), nil, "in the group 999 besides its own"}, // no name here, as in the service
		{status(uid, gid, "900"), []string{"900", "27"}, "in the group 27 sudo"},
		{"Uid:\t" + uid + "\nGid:\t" + gid + "\n", nil, "doesn't say"},
		{"", nil, "doesn't say"},
	} {
		err := accountIsSafe(c.status, c.listed, func(gid string) string { return names[gid] })
		if (err == nil) != (c.want == "") || (err != nil && (!strings.Contains(err.Error(), c.want) || !errors.Is(err, errAccount))) {
			t.Errorf("%q %v: %v", c.status, c.listed, err)
		}
	}
	for _, group := range rootGroups {
		if accountIsSafe(status(uid, "5\t5\t5\t5", ""), nil, func(string) string { return group }) == nil {
			t.Errorf("the group %s is allowed", group)
		}
	}
}

func TestOnlyAPersonAtTheMachineCounts(t *testing.T) {
	at := "UID=1000\nACTIVE=1\nSTATE=active\nREMOTE=0\nCLASS=user\nSEAT=seat0\n"
	for name, c := range map[string]struct {
		session string
		want    bool
	}{
		"at the machine":   {at, true},
		"over ssh":         {strings.Replace(strings.Replace(at, "SEAT=seat0\n", "", 1), "REMOTE=0", "REMOTE=1", 1), false},
		"no seat":          {strings.Replace(at, "SEAT=seat0\n", "", 1), false},
		"remote desktop":   {strings.Replace(at, "REMOTE=0", "REMOTE=1", 1), false},
		"the login screen": {strings.Replace(at, "CLASS=user", "CLASS=greeter", 1), false},
		"logged out":       {strings.Replace(at, "STATE=active", "STATE=closing", 1), false},
	} {
		dir := t.TempDir()
		if err := os.WriteFile(filepath.Join(dir, "3"), []byte(c.session), 0o644); err != nil {
			t.Fatal(err)
		}
		if got := seated(dir); got != c.want {
			t.Errorf("%s: %v", name, got)
		}
	}
	if seated(filepath.Join(t.TempDir(), "none")) {
		t.Error("a machine without logind is in use")
	}
}

func TestTheDiskWatchKeepsItsLastCountForTheMetrics(t *testing.T) {
	folder := t.TempDir()
	for _, dir := range []string{"data", "work"} {
		must(t, os.Mkdir(filepath.Join(folder, dir), 0o700))
	}
	must(t, os.WriteFile(filepath.Join(folder, "cgroup.procs"), nil, 0o600)) // the folder stands in for the job's cgroup
	w := &diskWatch{limits: Limits{DiskBytes: 1 << 30}, folder: folder, box: cgroup(folder)}
	if _, _, ok := w.use(); ok {
		t.Error("a count before the first one")
	}
	must(t, os.WriteFile(filepath.Join(folder, "data", "file"), make([]byte, 1<<20), 0o600))
	if why := w.ownFault(); why != "" {
		t.Fatal(why)
	}
	used, total, ok := w.use()
	if !ok || used < 1<<20 || used > 2<<20 || total != 1<<30 {
		t.Errorf("use: %d of %d, %v", used, total, ok)
	}
	must(t, os.WriteFile(filepath.Join(folder, "work", "more"), make([]byte, 1<<20), 0o600))
	if again, _, _ := w.use(); again != used {
		t.Errorf("it counted again: %d", again)
	}
}
