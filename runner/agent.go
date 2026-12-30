package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// The machine agent of partner compute (docs/compute/partner.md "The machine agent"). It asks Krater every half minute
// what to do, starts each job once with the runner that Krater names, and stops jobs when Krater says so and when the
// partner needs the machine, also when Krater can't be reached. Nothing connects to it but the site's other agents and
// runners, for models, when Krater turns that on (share.go).
//
// This file is the protocol, agentjob.go the life of a job, and agent_linux.go the machine: GPUs, cgroups, processes.

// agentVersion goes with each poll, for Krater's own staff, and is what the machines' updates compare (setup-machine.sh
// --updates): a change that installed agents need must raise it, or they never get it. The Dockerfile reads this line.
// Krater compares nothing with it: an agent that is too old for Krater's runner finds that out when the runner doesn't
// take its job (Agent.misfit).
const agentVersion = "1.8.0"

// GPU is one GPU of the machine as nvidia-smi describes it.
type GPU struct {
	GPUDevice
	Name     string `json:"name"`
	MemoryMB int64  `json:"memory_mb"`
}

// agentHost is the machine, and a stand-in in tests.
type agentHost interface {
	GPUs() ([]GPU, string, error) // the GPUs, and the newest CUDA version the driver supports
	Free(dir string) (int64, error)
	Limits(share float64) Limits // for a job with this share of the offered GPUs
	InUse() bool                 // someone sits at the machine
	// Start runs `<runner> sif-job <folder>`. The folder is ready but for job.json.
	Start(id, folder, runner string, spec JobSpec) (jobProcess, error)
	// Verify says if an image has a signature of a key in the configuration (verifyImage).
	Verify(ctx context.Context, image string) error
	// Prove runs the escape test in the folder with the agent's own program, and returns its exit code. shell: in the
	// sandbox of a job that has a shell.
	Prove(ctx context.Context, folder string, spec JobSpec, shell bool) int
	// Leftovers ends what an earlier agent left running, and returns the ids of jobs whose processes don't end.
	Leftovers() []string
	// EndOld tries again to end one of those, and says if it is gone. It leaves all others alone.
	EndOld(id string) bool
	// Used counts the space that the files in some folders take.
	Used(folders ...string) (int64, error)
	// Counters reads the machine's own use; the disk is that of the folder.
	Counters(folder string) hostCounters
	// Addresses are the machine's own on its networks.
	Addresses() ([]localAddress, error)
	// GPUUse reads every GPU's use now, by UUID. It can hang with the driver.
	GPUUse() map[string]gpuReading
}

type jobProcess interface {
	Wait() int   // the runner's exit code
	Stop()       // ask the runner to stop the job and save
	Kill() error // end every process of the job; nil when none is left
	Clean()      // remove what Start made besides files
	Tail() string
}

type Agent struct {
	Config *AgentConfig
	Token  string // the site's, to ask for each machine's own
	State  string // the agent's folder
	HTTP   *http.Client
	Host   agentHost

	shared    *sharedFolders
	sharedUse sharedUse
	written   writtenCount
	clusters  *sharedFolders // by cluster: copies of checkpoints
	images    *imageCache
	keys      []relayKey
	machines  []*machine
	poke      chan struct{} // poll sooner: something changed

	mu     sync.Mutex
	jobs   map[string]*agentJob
	cuda   string
	seenAt time.Time // when the GPUs were last looked at
	asking bool      // the driver has not answered yet
	busy   string    // why the machine isn't free for jobs now; blank: it is
	// The sandbox must hold on this machine before a job may start: at each start of the agent, and again after a job
	// found a hole.
	proven, proving bool
	relays          relayServers
	// The same test in the sandbox of a job with a shell, which has terminals and a way in. Until it passes, the
	// machine's jobs have no shell. They come all the same.
	shells    shellProof
	relayAway bool      // the last job or test had no answer from the relay
	proveAt   time.Time // not before
	// The runner that didn't take a job from this agent, by its sum. No job comes until Krater serves another one.
	misfit   string
	servedAt time.Time // when Krater was last asked for the runner that it serves
	// After a runner that couldn't prepare its job, how often in a row, and until when no job comes.
	unprepared int
	heldUntil  time.Time
	doubts     int // how often doubt or relayGone was called: a test that began before says nothing about it
	// Projects whose shared folder is full. Their next job waits until it is emptied.
	full map[string]bool

	ahead aheadFiles
	loan  loan
	share *fileShare
	// Public models, once for all projects (modelstore.go); nil: the projects' folders have them.
	models   modelStore
	modelsAt string
	use      *useSampler // the machine's own use, while it is free for jobs
}

// machine is what Krater calls one: GPUs of one model on this host.
type machine struct {
	ID   string `json:"id"`
	GPUs []GPU  `json:"gpus"` // in the order that Krater knows, which stays

	absent int // how many looks in a row a GPU didn't answer
	stopBy time.Time
	// Its last report, and the last that Krater answered, said that there is no room: a server of the relay is to be tested.
	saying, told bool

	lendTill time.Time // Krater lends it to staging until then, if nothing else is heard; zero: it doesn't

	over time.Time // when its jobs must be gone: stopBy, but never sooner than stopLead after it was learned

	// The rest is the poll loop's own.
	nextAt      time.Time
	fails       int
	token       string // this machine's, never logged
	onSiteToken bool   // Krater has no token for this machine, by its last answer
	said        string // the last log line about the token
}

// missing: one look that fails says little, because the driver answers late when it is busy.
func (m *machine) missing() bool { return m.absent >= 3 }

const (
	phaseStarting    = "starting"
	phaseRunning     = "running"
	phaseExited      = "exited"
	phaseInterrupted = "interrupted"
)

// --- the poll ---

type pollGPU struct {
	Name     string `json:"name"`
	MemoryMB int64  `json:"memory_mb"`
}

type pollJob struct {
	ID     string  `json:"id"`
	Phase  string  `json:"phase"`
	Detail *string `json:"detail"`
	// The job is over because its image isn't the one that Krater signed. Krater fails it and tells an admin.
	ImageUnverified bool `json:"image_unverified,omitempty"`
}

type pollRequest struct {
	Machine      string      `json:"machine"`
	GPUs         []pollGPU   `json:"gpus"`
	CUDA         string      `json:"cuda,omitempty"`
	DiskFreeGB   int64       `json:"disk_free_gb"`   // for a Krater that can't read Disk; 0 while no new job may come
	Disk         *diskReport `json:"disk,omitempty"` // not there while no new job may come
	Available    bool        `json:"available"`
	AgentVersion string      `json:"agent_version"`
	ImageKeys    []string    `json:"image_keys,omitempty"` // the ids of the keys that images are checked with
	ShellProven  bool        `json:"shell_proven"`         // its jobs can have a shell (shellProof)
	Jobs         []pollJob   `json:"jobs"`
	// The clusters whose checkpoint copies are here.
	Clusters []string `json:"clusters"`
	Images   []string `json:"images"`           // the whole ones, by their sums
	Relays   int      `json:"relays,omitempty"` // servers of the relay in this machine's settings, when there is more than one
	// It can download a model before the job comes (pollAnswer.PrefetchModel).
	FetchesModels bool `json:"fetches_models"`
	ModelParts    bool `json:"model_parts"` // also one that is stored in parts
	// It can pass models on to the site's other machines, and how, once Krater said so (pollAnswer.Share).
	SharesModels bool         `json:"shares_models"`
	Share        *shareReport `json:"share,omitempty"`
	// Where a machine is that Krater can lend to staging (lend.go); blank: it can't.
	Loan string `json:"loan,omitempty"`
	// The machine's own use. Not there without a figure from now, and never while the partner uses the machine
	// or outside the site's hours.
	Use *useReport `json:"use,omitempty"`
}

type assignment struct {
	ID           string            `json:"id"`
	Label        string            `json:"label"`
	Project      string            `json:"project"`
	GPUIndexes   []int             `json:"gpu_indexes"`
	DiskGB       int64             `json:"disk_gb"`
	Box          bool              `json:"box"`
	Env          map[string]string `json:"env"`
	RunnerSHA256 string            `json:"runner_sha256"` // blank for null
	SIF          *SIF              `json:"sif"`
	Cluster      string            `json:"cluster"` // its cluster's id; blank for null, and from an older Krater
	Relays       []int             `json:"relays"`  // RelayConfig.order; nil: only the first
	Models       []string          `json:"models"`  // the files of its model that may be in the store
}

type pollAnswer struct {
	PollSeconds int          `json:"poll_seconds"`
	StopBy      string       `json:"stop_by"`
	Stop        []string     `json:"stop"`
	Jobs        []assignment `json:"jobs"`
	// Of the clusters in the report, those that are over: their copies can go.
	Forget []string `json:"forget_clusters"`
	// Images that a job may soon need here (Agent.fetchAhead).
	Prefetch []SIF `json:"prefetch"`
	// The order of the relay's servers for the escape test. nil: only the first, as long as an admin hasn't turned the
	// others on.
	Relays []int `json:"relays"`
	// The same for one model.
	PrefetchModel *aheadModel `json:"prefetch_model"`
	// Pass models on to the site's other machines. nil: don't.
	Share *shareOrder `json:"share"`
	// Lend the machine to staging, until an answer without it.
	Lend bool `json:"lend"`
	// Files of models that another machine of the site has too, and that no job needs here.
	ForgetFiles []string `json:"forget_files"`
}

const (
	pollEvery   = 30 * time.Second // after no answer, and until Krater says otherwise
	pollRefused = 5 * time.Minute  // after a 422, and the longest after a 403 (refusedWait)
	maxGPUs     = 16               // of one machine in a poll
	maxPollJobs = 16
	maxClusters = 64
	maxImages   = 64

	// How long a cluster's copies stay when Krater doesn't say that it is over.
	clusterKeepDays = 14
)

// Setup prepares the agent's folder, ends what an earlier agent left, and finds the machine's GPUs.
func (a *Agent) Setup() error {
	a.jobs, a.full, a.poke = map[string]*agentJob{}, map[string]bool{}, make(chan struct{}, 1)
	a.use = newUseSampler(func() hostCounters { return a.Host.Counters(a.State) }, a.gpuUse)
	for _, dir := range []string{"images", "runners", "jobs", "seen", "tokens"} {
		if err := os.MkdirAll(filepath.Join(a.State, dir), 0o700); err != nil {
			return err
		}
	}
	a.images = &imageCache{Dir: filepath.Join(a.State, "images"), Max: a.Config.ImageCacheGB << 30,
		Reserve: a.keepFree, HTTP: a.HTTP, Free: a.Host.Free, Relieve: a.relieveModels}
	var err error
	if a.shared, err = newSharedFolders(a.State, a.Config.SharedKeepDays); err != nil { // also with shared_gb 0: old ones go
		return err
	}
	a.shared.changed = a.sharedUse.change
	if a.clusters, err = keptFolders(a.State, "clusters", "the checkpoint copies of cluster", clusterKeepDays); err != nil {
		return err
	}
	if err := a.openModels(); err != nil {
		return err
	}
	a.share = newFileShare(a.kept, func() bool {
		a.mu.Lock()
		defer a.mu.Unlock()
		return a.busy == "" && a.open(time.Now())
	})
	if err := a.findMachines(); err != nil {
		return err
	}
	if err := a.findTokens(); err != nil {
		return err
	}
	places := a.places()
	if have := len(a.Config.Relay.Addresses); have < places {
		return fmt.Errorf("relay.addresses has %d addresses, and this machine offers %d GPUs: each needs one", have, places)
	}
	if a.keys, err = relayKeys(a.State, places); err != nil {
		return err
	}
	if err := a.findOldJobs(); err != nil {
		return err
	}
	if projects := a.shared.Names(maxProjects); a.Config.SharedGB > 0 && len(projects) > 0 {
		go a.countSharedFolders(projects)
	}
	return nil
}

func (a *Agent) places() int {
	n := 0
	for _, m := range a.machines {
		n += len(m.GPUs)
	}
	return n
}

// findMachines groups the offered GPUs by model. The ids and the order of each group's GPUs are kept in a file: a
// position in the list is how Krater names a GPU, so it must not change, and the driver's order can.
func (a *Agent) findMachines() error {
	var gpus []GPU
	var cuda string
	err, inTime := error(nil), make(chan struct{})
	go func() { gpus, cuda, err = a.Host.GPUs(); close(inTime) }()
	select {
	case <-inTime:
	case <-time.After(time.Minute):
		return errors.New("the GPU driver doesn't answer")
	}
	if err != nil {
		return err
	}
	a.cuda, a.seenAt = cuda, time.Now()
	if len(a.Config.GPUs) > 0 {
		for _, want := range a.Config.GPUs {
			if !slices.ContainsFunc(gpus, func(g GPU) bool { return g.UUID == want }) {
				return errors.New("a GPU in the configuration isn't in this machine: compare it with nvidia-smi -L")
			}
		}
		gpus = slices.DeleteFunc(gpus, func(g GPU) bool { return !slices.Contains(a.Config.GPUs, g.UUID) })
	}
	path := filepath.Join(a.State, "machines.json")
	var known []*machine
	if data, err := os.ReadFile(path); err == nil {
		if err := json.Unmarshal(data, &known); err != nil {
			return fmt.Errorf("machines.json can't be read: %w", err)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	var machines []*machine
	for _, g := range gpus {
		same := func(m *machine) bool {
			return len(m.GPUs) > 0 && m.GPUs[0].Name == g.Name && m.GPUs[0].MemoryMB == g.MemoryMB
		}
		if i := slices.IndexFunc(machines, same); i >= 0 {
			machines[i].GPUs = append(machines[i].GPUs, g)
			continue
		}
		m := &machine{GPUs: []GPU{g}}
		if k := slices.IndexFunc(known, same); k >= 0 {
			m.ID = known[k].ID
		} else {
			id := make([]byte, 8)
			if _, err := rand.Read(id); err != nil {
				return err
			}
			m.ID = "m-" + hex.EncodeToString(id)
		}
		machines = append(machines, m)
	}
	if len(machines) == 0 {
		return errors.New("this machine has no GPU to offer")
	}
	for _, m := range machines {
		if len(m.GPUs) > maxGPUs {
			return fmt.Errorf("more than %d GPUs of one model: name those to offer in the configuration", maxGPUs)
		}
		place := map[string]int{}
		for _, k := range known {
			if k.ID == m.ID {
				for i, g := range k.GPUs {
					place[g.UUID] = i + 1
				}
			}
		}
		slices.SortFunc(m.GPUs, func(x, y GPU) int {
			px, py := place[x.UUID], place[y.UUID]
			switch { // known ones first, in their order, then new ones by UUID
			case px > 0 && py > 0:
				return px - py
			case px > 0:
				return -1
			case py > 0:
				return 1
			}
			return strings.Compare(x.UUID, y.UUID)
		})
	}
	slices.SortFunc(machines, func(x, y *machine) int { return strings.Compare(x.ID, y.ID) })
	a.machines = machines
	data, err := json.MarshalIndent(machines, "", "  ")
	if err != nil {
		return err
	}
	return writeFile(path, data)
}

// Run polls until ctx ends. What must go on while Krater doesn't answer (stops, the partner's own use) is in a loop of
// its own.
func (a *Agent) Run(ctx context.Context) {
	watching := make(chan struct{})
	go func() { a.watch(ctx); close(watching) }()
	go a.keepCounting(ctx)
	defer func() { <-watching }()
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		for _, m := range a.machines {
			if ctx.Err() == nil && !time.Now().Before(m.nextAt) {
				m.nextAt = time.Now().Add(a.poll(ctx, m))
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-a.poke:
			for _, m := range a.machines {
				if soon := time.Now().Add(2 * time.Second); m.fails == 0 && m.nextAt.After(soon) {
					m.nextAt = soon
				}
			}
		case <-ticker.C:
		}
	}
}

func (a *Agent) watch(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	var cleaned time.Time
	sampling := false
	for {
		a.lookAround()
		if !sampling { // only now that it is known whether the partner uses the machine
			sampling = true
			go a.use.run(ctx)
		}
		a.enforce(time.Now())
		a.prove(ctx)
		a.askForRunner(ctx)
		if time.Since(cleaned) > time.Hour {
			cleaned = time.Now()
			go a.clean()
		}
		select {
		case <-ctx.Done(): // here and not after Run, which can still wait for the driver or for Krater
			a.setBusy(agentStops)
			return
		case <-ticker.C:
		}
	}
}

const agentStops = "the agent stops"

// Shutdown gives each job time to save when the service stops, and tells Krater, so that the jobs move now and not
// after minutes without a poll. What is left ends with the service.
func (a *Agent) Shutdown() {
	a.setBusy(agentStops)
	busy := func() bool {
		return slices.ContainsFunc(a.held(nil), func(j agentJob) bool { return !j.gone })
	}
	for end := time.Now().Add(stopLead + 10*time.Second); busy() && time.Now().Before(end); time.Sleep(100 * time.Millisecond) {
		a.enforce(time.Now())
	}
	for _, m := range a.machines {
		a.poll(context.Background(), m)
	}
}

// lookAround sees if the machine is still free for jobs. If not, its jobs stop at once, without waiting for Krater:
// the partner's own use comes first.
func (a *Agent) lookAround() {
	why := ""
	if _, err := os.Stat(filepath.Join(a.State, "pause")); err == nil {
		why = "the machine is paused"
	} else if a.Config.PauseWhenInUse && a.Host.InUse() {
		why = "someone uses the machine"
	}
	if lent := a.lending(why, time.Now()); why == "" {
		why = lent
	}
	a.setBusy(why)
}

func (a *Agent) setBusy(why string) {
	a.mu.Lock()
	changed := a.busy != why
	a.busy = why
	a.use.pause(why != "" || !a.open(time.Now()))
	a.mu.Unlock()
	if why != "" {
		a.fetchAhead(nil, nil, nil)
		for _, j := range a.held(nil) {
			a.stop(j.ID, why)
		}
	}
	if changed {
		if why == "" {
			why = "nothing: free again"
		}
		logf(saysBusy+"%s", why)
		a.wake()
	}
}

func (a *Agent) wake() {
	select {
	case a.poke <- struct{}{}:
	default:
	}
}

// open says whether Krater may use the machine at this hour, by its last answers. Before the first one nobody knows, and
// outside the site's hours the use is the partner's own. a.mu is held.
func (a *Agent) open(now time.Time) bool {
	return slices.ContainsFunc(a.machines, func(m *machine) bool { return now.Before(m.stopBy) })
}

// gpuUse asks the driver for the GPUs' use, but not while another question to it has no answer.
func (a *Agent) gpuUse() map[string]gpuReading {
	a.mu.Lock()
	stuck := a.asking
	a.mu.Unlock()
	if stuck {
		return nil
	}
	return a.Host.GPUUse()
}

// lookPatience is how long a poll waits for the GPU driver.
var lookPatience = 10 * time.Second

// look refreshes what is known about the GPUs, at most once in 20 seconds. A driver that hangs in the kernel can't be
// given up, so it is asked in a goroutine of its own, one at a time, and no answer in time counts as GPUs that are gone.
// An answer that comes later still counts.
func (a *Agent) look() {
	a.mu.Lock()
	if time.Since(a.seenAt) < 20*time.Second {
		a.mu.Unlock()
		return
	}
	a.seenAt = time.Now()
	answered := make(chan struct{})
	if !a.asking {
		a.asking = true
		go func() {
			gpus, cuda, err := a.Host.GPUs()
			a.mu.Lock()
			defer a.mu.Unlock()
			a.asking = false
			a.saw(gpus, cuda, err)
			close(answered)
		}()
	}
	a.mu.Unlock()
	select {
	case <-answered:
	case <-time.After(lookPatience):
		a.mu.Lock()
		defer a.mu.Unlock()
		if a.asking {
			a.saw(nil, "", errors.New("the GPU driver doesn't answer"))
		}
	}
}

// saw takes in an answer of the driver's. a.mu is held.
func (a *Agent) saw(gpus []GPU, cuda string, err error) {
	if err == nil {
		a.cuda = cuda
	}
	for _, m := range a.machines {
		all := err == nil
		for i := range m.GPUs {
			k := slices.IndexFunc(gpus, func(now GPU) bool { return now.UUID == m.GPUs[i].UUID })
			if all = all && k >= 0; k >= 0 {
				m.GPUs[i].Minor = gpus[k].Minor
			}
		}
		before := m.missing()
		if m.absent++; all {
			m.absent = 0
		}
		if m.missing() != before {
			logf("all GPUs of %s answer: %v", m.ID, all)
		}
	}
}

// available says if a job may start on the machine now. a.mu is held.
func (a *Agent) available(m *machine) bool {
	if a.busy != "" || m.missing() {
		return false
	}
	// "Not available" ends the machine's jobs too, so these two take it out only while it has none.
	return a.proven && !((a.relayAway || a.misfit != "") && a.idle())
}

// idle: no job has a process or a folder here. a.mu is held.
func (a *Agent) idle() bool {
	for _, j := range a.jobs {
		if !j.gone {
			return false
		}
	}
	return true
}

// biggestImage: Krater takes no image that is bigger than its job's disk, and by default none over 30 GB compressed.
const biggestImage = 30 << 30

// spare is the disk for new jobs, beside all that the jobs here may still need: accept and the promise to Krater both go
// by it, and keepFree is never more than what is taken off here. Images and models that no job needs make room. `more` are
// jobs that aren't here yet: only for them does what their shared folder holds already count (sharedLeft). The disk of a
// job has room for its model, so what it uses of the store is part of that. a.mu is held.
func (a *Agent) spare(more ...*agentJob) (int64, error) {
	free, err := a.Host.Free(a.State)
	if err != nil {
		return 0, err
	}
	free += a.writtenBytes(free) - a.Config.ReserveDiskGB<<30
	projects, images := map[string]bool{}, map[string]int64{}
	for _, j := range slices.AppendSeq(more, maps.Values(a.jobs)) {
		if !j.gone {
			free -= max(j.disk-j.lent, 0) + j.copies
			projects[j.Project] = true
			if j.phase == phaseStarting {
				images[j.sif.SHA256] = j.sif.Bytes
			}
		}
	}
	for project := range projects {
		free -= a.sharedLeft(project)
	}
	return free + a.images.spare(images) + a.idleBytes(), nil
}

// request describes the machine now, and returns the jobs whose end Krater learns with it. A Krater that doesn't know
// `disk` may give a job to each free GPU before the next poll, and counts only their disk. So room for an image and a
// shared folder for each is off disk_free_gb.
func (a *Agent) request(m *machine) (pollRequest, []string) {
	a.look()
	jobs := a.held(m)
	var share *shareReport // before the lock: it reads folders
	if a.Config.SharedGB > 0 {
		if share = a.share.report(a.addresses()); share != nil {
			share.Idle = a.idleModels()
		}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	r := pollRequest{SharesModels: a.Config.SharedGB > 0, Share: share, Machine: m.ID, CUDA: a.cuda, AgentVersion: agentVersion, ShellProven: a.proven && a.shells.passed, Jobs: []pollJob{}, Available: a.available(m),
		ImageKeys: imageKeyIDs(a.Config.ImageKeys), Clusters: a.clusters.Names(maxClusters), Images: a.images.Names(maxImages), FetchesModels: a.Config.SharedGB > 0, ModelParts: true}
	if a.loan.here {
		r.Loan = a.loan.state
	}
	m.saying = a.relays.trying
	if more := len(a.Config.Relay.More); more > 0 {
		r.Relays = 1 + more
	}
	for _, g := range m.GPUs { // the whole list, also when the driver lost one: positions in a shorter one would mean other GPUs
		r.GPUs = append(r.GPUs, pollGPU{g.Name, g.MemoryMB})
	}
	if a.busy == "" && time.Now().Before(m.stopBy) {
		r.Use = a.use.report(time.Now(), m.GPUs)
	}
	taken := a.taken()
	open := func(gpus []GPU) (n int64) {
		for _, g := range gpus {
			n += int64(1 - btoi(taken[g.UUID]))
		}
		return n
	}
	spare, err := a.spare()
	free := spare
	for _, each := range a.machines {
		free -= open(each.GPUs) * a.Config.SharedGB << 30
	}
	// Without disk, Krater gives no new job, and those that run go on.
	if err == nil && !a.relayAway && !a.relays.trying && !a.relays.recheck && a.misfit == "" && !time.Now().Before(a.heldUntil) {
		share := max(free, 0) / int64(len(a.machines))
		r.DiskFreeGB = max(share-max(open(m.GPUs), 1)*biggestImage, share/2) >> 30
		r.Disk = a.disk(spare)
	}
	// Those with processes first: they hold GPUs, and Krater must not count them as lost.
	slices.SortStableFunc(jobs, func(x, y agentJob) int { return btoi(x.gone) - btoi(y.gone) })
	var ended []string
	for _, j := range jobs[:min(len(jobs), maxPollJobs)] {
		p := pollJob{ID: j.ID, Phase: j.phase, ImageUnverified: j.unverified}
		if j.detail != "" {
			p.Detail = &j.detail
		}
		r.Jobs = append(r.Jobs, p)
		if j.gone {
			ended = append(ended, j.ID)
		}
	}
	return r, ended
}

func btoi(b bool) int {
	if b {
		return 1
	}
	return 0
}

// send posts to the partner API with a token, and reads the answer.
func (a *Agent) send(ctx context.Context, what, token string, content any) (answered, error) {
	body, err := json.Marshal(content)
	if err != nil {
		return answered{}, err
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, a.Config.KraterURL+"/partner/v1/"+what, bytes.NewReader(body))
	if err != nil {
		return answered{}, err
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := withoutRedirects(a.HTTP).Do(req)
	if err != nil {
		return answered{}, fmt.Errorf("Krater doesn't answer: %w", withoutURL(err))
	}
	defer resp.Body.Close()
	answer := answered{status: resp.StatusCode, header: resp.Header, at: time.Now()}
	answer.text, err = io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil && resp.StatusCode == http.StatusOK {
		return answered{}, fmt.Errorf("Krater's answer broke off: %w", withoutURL(err))
	}
	return answer, nil
}

// poll sends one report and carries out the answer. It returns the wait before the next.
func (a *Agent) poll(ctx context.Context, m *machine) time.Duration {
	report, ended := a.request(m)
	resp, err := a.report(ctx, m, report)
	if err != nil {
		a.trouble(m, "%v", err)
		return pollEvery
	}
	text := resp.text
	switch {
	case resp.status == http.StatusOK:
	case resp.refused():
		wait := refusedWait(m.fails)
		a.trouble(m, "Krater refuses this agent's token: %s", printable(truncate(string(text), 300)))
		return wait
	case resp.status == http.StatusUnprocessableEntity:
		a.trouble(m, "Krater can't read this agent's report (version %s): %s", agentVersion, printable(truncate(string(text), 300)))
		return pollRefused
	case resp.status == http.StatusTooManyRequests:
		a.trouble(m, "Krater asks for fewer polls")
		seconds, _ := strconv.Atoi(resp.header.Get("Retry-After"))
		return min(max(time.Duration(seconds)*time.Second, 5*time.Second), time.Hour)
	default:
		a.trouble(m, "Krater answered %d", resp.status)
		return pollEvery
	}
	var answer pollAnswer
	if err := json.Unmarshal(text, &answer); err != nil {
		a.trouble(m, "Krater's answer can't be read") // not the error: the answer holds tokens
		return pollEvery
	}
	stopBy, err := time.Parse(time.RFC3339, answer.StopBy)
	if err != nil {
		a.trouble(m, "Krater's answer has no stop_by")
		return pollEvery
	}
	if m.fails > 0 {
		logf("Krater answers again")
		m.fails = 0
	}
	a.mu.Lock()
	for _, id := range ended { // Krater heard that these ended: the next poll leaves them out
		delete(a.jobs, id)
	}
	a.mu.Unlock()
	// By Krater's clock, not this machine's, which may be wrong. What is left goes on this machine's monotonic clock: a
	// clock that is set while Krater is away moves no deadline.
	kratersNow, err := http.ParseTime(resp.header.Get("Date"))
	if err != nil {
		kratersNow = resp.at
	}
	a.setStopBy(m, resp.at.Add(stopBy.Sub(kratersNow)))
	for _, id := range answer.Forget {
		if uuidPattern.MatchString(id) {
			go a.forget(id)
		}
	}
	for _, id := range answer.Stop {
		a.stop(id, "Krater asked")
	}
	for _, job := range answer.Jobs {
		if !slices.Contains(answer.Stop, job.ID) {
			a.assign(m, job)
		}
	}
	a.mu.Lock()
	if m.lendTill = (time.Time{}); answer.Lend {
		m.lendTill = time.Now().Add(lendFor)
	}
	a.relays.order = answer.Relays
	m.told = m.told || m.saying // and the jobs of this answer have their GPUs
	a.mu.Unlock()
	if a.Config.SharedGB > 0 {
		a.share.follow(m.ID, answer.Share, a.addresses())
		a.forgetModels(answer.ForgetFiles)
	}
	a.fetchAhead(m, answer.Prefetch, answer.PrefetchModel)
	return min(max(time.Duration(answer.PollSeconds)*time.Second, 5*time.Second), 5*time.Minute)
}

func (a *Agent) addresses() []localAddress {
	found, err := a.Host.Addresses()
	if err != nil {
		return nil
	}
	return found
}

// refusedWait: soon at first, since a refusal may be over in a moment (Krater restarts, an admin just approved this
// machine), then no more often than every 5 minutes.
func refusedWait(before int) time.Duration {
	return min(pollEvery<<min(before, 4), pollRefused)
}

// trouble logs the first of a row of failures, and then one an hour or so.
func (a *Agent) trouble(m *machine, format string, args ...any) {
	if m.fails%120 == 0 {
		logf(format, args...)
	}
	m.fails++
}

// --- stopping ---

// setStopBy takes the latest answer's moment, earlier or later, and hands it to the machine's running jobs. Where it
// comes too soon to save the work (it is "now" when a window closes early), the jobs get stopLead from when that was
// learned, and no more from the answers after it.
func (a *Agent) setStopBy(m *machine, by time.Time) {
	now := time.Now()
	a.mu.Lock()
	over := by
	if soonest := now.Add(stopLead); over.Before(soonest) {
		over = soonest
		if !m.over.IsZero() && m.over.Before(soonest) { // learned before
			over = m.over
			if by.After(over) {
				over = by
			}
		}
	}
	m.stopBy, m.over = by, over
	a.mu.Unlock()
	for _, j := range a.held(m) {
		if j.proc != nil && !j.gone {
			if err := a.writeStopBy(j.ID, over); err != nil {
				logf("%s: %v", j.Label, err)
				a.stop(j.ID, "its stop time can't be written")
			}
		}
	}
}

func (a *Agent) writeStopBy(id string, by time.Time) error {
	return writeFile(filepath.Join(a.State, "jobs", id, "stop-by"), []byte(by.UTC().Format(time.RFC3339)))
}

// stop asks the job to save and end, once. enforce ends it if it doesn't.
func (a *Agent) stop(id, why string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	j := a.jobs[id]
	if j == nil || !j.stopping.IsZero() || j.final() {
		return
	}
	logf("%s: stopping: %s", j.Label, why)
	j.stopping, j.why = time.Now(), why
	if j.cancel != nil {
		j.cancel()
	}
	if j.proc != nil {
		j.proc.Stop()
	}
}

// enforce ends the jobs whose time is up, with what Krater said last: it needs no contact.
func (a *Agent) enforce(now time.Time) {
	for _, j := range a.held(nil) {
		a.mu.Lock()
		over := j.machine.over
		a.mu.Unlock()
		if j.gone || j.final() || over.IsZero() {
			continue
		}
		if !now.Before(over.Add(-stopLead)) {
			a.stop(j.ID, "the machine is needed")
		}
		// One that was asked to stop gets no longer than it needs to save.
		if late := j.stopping.Add(stopLead + 30*time.Second); !j.stopping.IsZero() && late.Before(over) {
			over = late
		}
		if !now.Before(over) && j.proc != nil {
			a.kill(j.ID)
		}
	}
}

func (a *Agent) kill(id string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	j := a.jobs[id]
	if j == nil || j.killing || j.proc == nil {
		return
	}
	j.killing = true
	proc, label := j.proc, j.Label
	go func() {
		if err := proc.Kill(); err != nil {
			logf("%s: %v", label, err)
		}
		a.mu.Lock()
		j.killing = false
		a.mu.Unlock()
	}()
}
