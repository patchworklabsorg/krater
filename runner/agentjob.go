package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
)

// agentJob is one job of this machine, from the answer that brings it to the poll that tells Krater it is gone. All of
// it is under Agent.mu but for what never changes: the first line.
type agentJob struct {
	ID, Label, Project string
	Cluster            string // blank: it isn't one of a cluster's machines
	machine            *machine
	gpus               []GPUDevice
	disk               int64 // bytes it asked for

	phase, detail string
	gone          bool   // no process of it is left, and its folder is removed
	sif           SIF    // these two as Krater's latest answer has them
	runnerSHA     string //
	runner        string // the file that it runs
	stopping      time.Time
	why           string // it was asked to stop
	killing       bool
	sharesFolder  bool  // it has the project's shared folder, or had it
	sharedFull    bool  // the runner didn't start it for that
	unverified    bool  // its image failed the check, so nothing of it ran
	copies        int64 // bytes that its cluster's checkpoint copies may take here
	lent          int64 // bytes of its model that were in the store when it came (lendModels)

	cancel context.CancelFunc
	proc   jobProcess
}

func (j *agentJob) final() bool { return j.phase == phaseExited || j.phase == phaseInterrupted }

// jobRecord is in the job's folder, so that an agent that starts again knows whose processes and folder it finds.
type jobRecord struct {
	Machine string      `json:"machine"`
	Label   string      `json:"label"`
	Project string      `json:"project"`
	Cluster string      `json:"cluster,omitempty"`
	GPUs    []GPUDevice `json:"gpus"`
}

const recordFile = "agent.json"

// held returns copies of the machine's jobs, or of all.
func (a *Agent) held(m *machine) []agentJob {
	a.mu.Lock()
	defer a.mu.Unlock()
	var out []agentJob
	for _, j := range a.jobs {
		if m == nil || j.machine == m {
			out = append(out, *j)
		}
	}
	slices.SortFunc(out, func(x, y agentJob) int { return strings.Compare(x.ID, y.ID) })
	return out
}

// findOldJobs: the jobs of an earlier agent ended with its service. They stay in the polls until Krater heard it, and
// one whose processes don't end stays until they do, because the first poll without a job frees its GPUs for the next.
func (a *Agent) findOldJobs() error {
	stuck := a.Host.Leftovers()
	folders, err := os.ReadDir(filepath.Join(a.State, "jobs"))
	if err != nil {
		return err
	}
	for _, f := range folders {
		j := &agentJob{ID: f.Name(), machine: a.machines[0], phase: phaseInterrupted, detail: "the machine's agent started again"}
		folder := filepath.Join(a.State, "jobs", j.ID)
		var record jobRecord
		if data, err := os.ReadFile(filepath.Join(folder, recordFile)); err == nil && json.Unmarshal(data, &record) == nil {
			j.Label, j.Project, j.gpus, j.sharesFolder = record.Label, record.Project, record.GPUs, true
			j.Cluster = record.Cluster
			for _, m := range a.machines {
				if m.ID == record.Machine {
					j.machine = m
				}
			}
		}
		_ = os.Remove(filepath.Join(folder, "env.json"))
		a.jobs[j.ID] = j
	}
	for _, j := range a.held(nil) { // when all are known: a project's folder may belong to several
		j, folder := a.jobs[j.ID], filepath.Join(a.State, "jobs", j.ID)
		go func() {
			for gone := !slices.Contains(stuck, j.ID); !gone; gone = a.Host.EndOld(j.ID) {
				time.Sleep(leftoverEvery)
			}
			removeFolder(folder)
			a.checkShared(j)
			a.finished(j)
			a.emptyShared(j.Project)
			a.countShared(j.Project)
		}()
	}
	return nil
}

var leftoverEvery = 10 * time.Second

// assign takes a job of Krater's answer: a new one is started, a known one gets its fresh image address and runner.
func (a *Agent) assign(m *machine, job assignment) {
	if !uuidPattern.MatchString(job.ID) {
		logf("an assignment has no proper id")
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if j := a.jobs[job.ID]; j != nil {
		if job.SIF != nil && job.SIF.SHA256 == j.sif.SHA256 {
			j.sif.URL = job.SIF.URL // blank for null: then there is none until the next answer
		}
		if job.RunnerSHA256 != "" {
			if j.phase == phaseStarting {
				a.otherRunner(job.RunnerSHA256) // Krater names the old one for as long as a job runs
			}
			j.runnerSHA = job.RunnerSHA256
		}
		return
	}
	j := &agentJob{ID: job.ID, Label: printable(truncate(job.Label, 100)), Project: job.Project, machine: m, phase: phaseStarting,
		disk: job.DiskGB << 30, runnerSHA: job.RunnerSHA256, Cluster: job.Cluster}
	folder := filepath.Join(a.State, "jobs", j.ID)
	err := a.accept(m, j, job, folder)
	a.jobs[j.ID] = j
	defer a.wake()
	if err != nil {
		logf("%s: not started: %v", j.Label, err)
		j.phase, j.detail, j.gone = phaseInterrupted, err.Error(), true
		return
	}
	logf("%s: accepted, %d GPUs", j.Label, len(j.gpus))
	var ctx context.Context
	ctx, j.cancel = context.WithCancel(context.Background())
	a.images.hold(j.sif.SHA256, 1)
	a.lookAhead() // a job's download comes first
	go a.live(ctx, j, job, folder)
}

// accept checks the assignment and writes the job's folder. Its error goes to Krater: no name or path of the machine
// may be in it.
func (a *Agent) accept(m *machine, j *agentJob, job assignment, folder string) error {
	// Each id starts once, ever: also when this agent forgot the job and Krater didn't.
	seen := filepath.Join(a.State, "seen", j.ID)
	if _, err := os.Lstat(seen); err == nil {
		return errors.New("this job was on this machine before")
	}
	if err := writeFile(seen, nil); err != nil {
		return errors.New("the machine can't write to its disk")
	}
	if sha256Hex.MatchString(job.RunnerSHA256) {
		a.otherRunner(job.RunnerSHA256)
	}
	switch {
	case !a.available(m), a.proving: // the test has a GPU and its place at the relay
		return errors.New("the machine is not available")
	case a.misfit != "":
		return errMisfit
	case job.Box:
		return errors.New("this machine doesn't run boxes")
	case job.SIF == nil || !sha256Hex.MatchString(job.SIF.SHA256) || job.SIF.Bytes <= 0:
		return errors.New("there is no image for this machine")
	case !sha256Hex.MatchString(job.RunnerSHA256):
		return errors.New("there is no runner for this machine")
	case !uuidPattern.MatchString(job.Project):
		return errors.New("the project has no proper id")
	case job.Cluster != "" && !uuidPattern.MatchString(job.Cluster):
		return errors.New("the cluster has no proper id")
	case job.Env["KRATER_JOB_TOKEN"] == "" || !strings.HasPrefix(job.Env["KRATER_RUNNER_URL"], "https://"):
		return errors.New("the job's environment is missing")
	case len(job.GPUIndexes) == 0 || job.DiskGB <= 0 || job.DiskGB > 1<<20:
		return errors.New("the job names no GPU or disk")
	}
	taken := a.taken()
	var gpus []GPUDevice
	for _, i := range job.GPUIndexes {
		if i < 0 || i >= len(m.GPUs) || taken[m.GPUs[i].UUID] {
			return errors.New("a GPU of the job isn't free")
		}
		taken[m.GPUs[i].UUID] = true
		gpus = append(gpus, m.GPUs[i].GPUDevice)
	}
	// In the order of the answer: a job that comes now can't take the room of one before it.
	j.sif = *job.SIF
	if spare, err := a.spare(j); err != nil || spare < 0 {
		return errors.New("the machine's disk is almost full")
	}
	// Krater gives the job's environment until the first poll that reports the job, so it is on the disk before that.
	env, err := json.Marshal(job.Env)
	record, err2 := json.Marshal(jobRecord{m.ID, j.Label, j.Project, j.Cluster, gpus})
	if err = errors.Join(err, err2); err == nil {
		err = os.Mkdir(folder, 0o700)
	}
	if err == nil {
		err = errors.Join(writeFile(filepath.Join(folder, recordFile), record), writeFile(filepath.Join(folder, "env.json"), env))
	}
	if err != nil {
		removeFolder(folder)
		return errors.New("the machine can't write to its disk")
	}
	j.gpus = gpus
	return nil
}

// taken has the GPUs of the jobs that are here. a.mu is held.
func (a *Agent) taken() map[string]bool {
	out := map[string]bool{}
	for _, j := range a.jobs {
		if !j.gone {
			for _, g := range j.gpus {
				out[g.UUID] = true
			}
		}
	}
	return out
}

// live is a job's life from its download to its last process.
func (a *Agent) live(ctx context.Context, j *agentJob, job assignment, folder string) {
	defer a.images.hold(job.SIF.SHA256, -1)
	phase, detail := a.runJob(ctx, j, job, folder)
	_ = os.Remove(filepath.Join(folder, "env.json"))
	a.mu.Lock()
	j.phase, j.detail = phase, detail
	proc := j.proc
	a.mu.Unlock()
	logf("%s: %s: %s", j.Label, phase, detail)
	a.wake()
	if proc != nil {
		for said := false; ; time.Sleep(killEvery) {
			err := proc.Kill()
			if err == nil {
				break
			}
			if !said {
				logf("%s: %v; its GPUs stay taken until they do", j.Label, err)
				said = true
			}
		}
		proc.Clean()
	}
	removeFolder(folder)
	a.checkShared(j) // before the poll that frees its GPUs for the project's next job
	a.finished(j)
	a.emptyShared(j.Project)
	a.countShared(j.Project)
}

var killEvery = 5 * time.Second

func (a *Agent) finished(j *agentJob) {
	a.mu.Lock()
	j.gone = true
	a.forgetWritten()
	a.mu.Unlock()
	a.wake()
}

// --- shared folders that are full ---

// sharedAgain is how often a job that waits for its project's folder looks at it.
var sharedAgain = 30 * time.Second

func (a *Agent) sharedPath(project string) string { return filepath.Join(a.State, "shared", project) }

// checkShared notes if a job that ended left its project's folder too full, whatever its runner said: one that is stopped
// for that while it runs looks like any other that is stopped.
func (a *Agent) checkShared(j *agentJob) {
	a.mu.Lock()
	full, had := j.sharedFull, j.sharesFolder
	a.mu.Unlock()
	if !had || a.Config.SharedGB == 0 {
		return
	}
	if full = full || a.overFull(j.Project); full {
		a.mu.Lock()
		a.full[j.Project] = true
		a.mu.Unlock()
	}
}

func (a *Agent) overFull(project string) bool {
	if _, err := os.Lstat(a.sharedPath(project)); err != nil {
		return false
	}
	used, err := a.Host.Used(a.sharedPath(project))
	return err != nil || used > a.Config.SharedGB<<30
}

// emptyShared empties a project's full folder once no job that has it is here.
func (a *Agent) emptyShared(project string) {
	a.mu.Lock()
	full := a.full[project]
	a.mu.Unlock()
	if !full {
		return
	}
	sharing := func() map[string]bool {
		out := map[string]bool{}
		for _, j := range a.held(nil) {
			out[j.Project] = out[j.Project] || (j.sharesFolder && !j.gone)
		}
		return out
	}
	// Until the mark is off, no job gets the folder (shareFolder).
	if a.shared.Empty(project, "it is full, or its files can't be counted", sharing) {
		a.mu.Lock()
		delete(a.full, project)
		a.mu.Unlock()
		a.shared.Clean(a.liveProjects)
	}
}

// shareFolder gives the job its project's folder. One that is full is emptied first, and the job waits until the
// project's other jobs have ended, as `starting`: to give it back would count as a start that failed.
func (a *Agent) shareFolder(ctx context.Context, j *agentJob) (string, error) {
	if a.Config.SharedGB == 0 {
		return "", nil
	}
	for said := false; ; {
		a.mu.Lock()
		if !a.full[j.Project] {
			j.sharesFolder = true
			a.mu.Unlock()
			return a.shared.Folder(j.Project)
		}
		a.mu.Unlock()
		if !said {
			logf("%s: waits until its project's shared folder is emptied", j.Label)
			said = true
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(sharedAgain):
		}
		a.emptyShared(j.Project)
		if !a.overFull(j.Project) { // a job that still runs made room
			a.mu.Lock()
			delete(a.full, j.Project)
			a.mu.Unlock()
		}
	}
}

// --- a cluster's checkpoint copies ---

// copiesFolder gives the job its cluster's folder, and how much it may hold: as much as the job's own disk, or what the
// machine has left. Blank: too little is left, and the cluster has no copies here.
func (a *Agent) copiesFolder(j *agentJob) (string, int64) {
	if j.Cluster == "" {
		return "", 0
	}
	folder, err := a.clusters.Folder(j.Cluster)
	if err != nil {
		logf("%s: no folder for checkpoint copies: %v", j.Label, err)
		return "", 0
	}
	used, err := a.Host.Used(folder)
	if err != nil {
		logf("%s: its cluster's checkpoint copies can't be counted: %v", j.Label, err)
		return "", 0
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	spare, err := a.spare()
	// The cluster's next job here must still fit by what Krater then reads (disk), or the machine that has the copies is
	// the one that it can't have. It needs just what this one gives back. But each kind of GPU here shows only its part
	// of the free disk, so for each other kind as much must be free again. The 1 GB is for rounding.
	spare -= int64(len(a.machines)-1)*(j.disk+roundUpGB(j.sif.Bytes)<<30+a.Config.SharedGB<<30) + 1<<30
	most := min(used+max(spare, 0), j.disk)
	if err != nil || most < leastCopies {
		logf("%s: there is no room for checkpoint copies", j.Label)
		return "", 0
	}
	j.copies = most
	return folder, most
}

const leastCopies = 1 << 30

func (a *Agent) liveClusters() map[string]bool {
	out := map[string]bool{}
	for _, j := range a.held(nil) {
		out[j.Cluster] = out[j.Cluster] || !j.gone
	}
	return out
}

// forget removes the copies of a cluster that is over. While a job of it is here, the next answers ask again.
func (a *Agent) forget(cluster string) {
	if _, err := os.Lstat(filepath.Join(a.State, "clusters", cluster)); err != nil {
		return
	}
	if a.clusters.Empty(cluster, "it is over", a.liveClusters) {
		a.clusters.Clean(a.liveClusters)
	}
}

// keepFree is the disk that must stay free: the machine's own, and what the jobs here may still write.
func (a *Agent) keepFree() int64 {
	left := func(most int64, folders ...string) int64 {
		if used, err := a.Host.Used(folders...); err == nil {
			return max(most-used, 0)
		}
		return most
	}
	keep, projects := a.Config.ReserveDiskGB<<30, map[string]bool{}
	for _, j := range a.held(nil) {
		if !j.gone {
			data := filepath.Join(a.State, "jobs", j.ID, "data")
			own := left(j.disk, data, filepath.Join(filepath.Dir(data), "work"))
			if lent, err := a.Host.Used(filepath.Join(filepath.Dir(data), "models")); err == nil {
				own = max(own-lent, 0) // of its model, for which its disk has room
			}
			keep += own
			projects[j.Project] = true
			if j.copies > 0 {
				keep += left(j.copies, filepath.Join(a.State, "clusters", j.Cluster))
			}
		}
	}
	for project := range projects {
		keep += left(a.Config.SharedGB<<30, a.sharedPath(project))
	}
	return keep
}

// runnerTries is how many answers in a row may name another runner than the one that Krater serves.
const runnerTries = 6

// runJob gets what the job needs, runs it, and returns how it ended for Krater.
func (a *Agent) runJob(ctx context.Context, j *agentJob, job assignment, folder string) (phase, detail string) {
	latest := func() agentJob {
		a.mu.Lock()
		defer a.mu.Unlock()
		return *j
	}
	notStarted := func(detail string, err error) (string, string) {
		if ctx.Err() != nil {
			return phaseInterrupted, "stopped before it ran: " + latest().why
		}
		if err != nil {
			logf("%s: %v", j.Label, err)
		}
		return phaseInterrupted, detail
	}
	unverified := func(err error) (string, string) {
		if ctx.Err() == nil {
			a.mu.Lock()
			j.unverified = true
			a.mu.Unlock()
		}
		return notStarted(errUnverified.Error(), err)
	}
	a.lendModels(j, folder, job.Models) // before anything makes room
	image, err := a.images.Get(ctx, func() SIF { return latest().sif })
	switch {
	case errors.Is(err, errWrongImage) && len(a.Config.ImageKeys) > 0:
		return unverified(err)
	case errors.Is(err, errWrongImage), errors.Is(err, errNoRoom):
		return notStarted(err.Error(), nil)
	case err != nil:
		return notStarted("the image can't be stored", err)
	}
	if len(a.Config.ImageKeys) > 0 {
		if err := a.Host.Verify(ctx, image); errors.Is(err, errUnverified) {
			return unverified(err)
		} else if err != nil {
			return notStarted("the image's signature can't be checked", err)
		}
	}
	sharedFolder, err := a.shareFolder(ctx, j)
	if err != nil {
		return notStarted("the project's shared folder can't be made", err)
	}
	// After the image, and by the latest answer: a deploy of Krater's replaces the runner at any time. It comes only from
	// the Krater of this machine's configuration, whatever address the job names.
	runner := ""
	for bad := 0; ; {
		runner, err = fetchRunner(ctx, a.HTTP, filepath.Join(a.State, "runners"), a.Config.KraterURL, latest().runnerSHA)
		if err == nil {
			break
		}
		if errors.Is(err, errMismatch) {
			if bad++; bad == runnerTries {
				return notStarted("the runner isn't what Krater said", err)
			}
			a.wake()
		}
		logf("%s: fetching the runner: %v; trying again", j.Label, withoutURL(err))
		select {
		case <-ctx.Done():
			return notStarted("", nil)
		case <-time.After(imageRetry):
		}
	}
	if err := a.images.makeRoom("", 0); err != nil {
		return notStarted("the machine's disk is almost full", err)
	}
	spec := a.spec(j.gpus, job.DiskGB<<30, a.usableRelays(job.Relays))
	spec.SIF, spec.SIFBytes, spec.SIFSHA256 = image, job.SIF.Bytes, job.SIF.SHA256
	if sharedFolder != "" {
		spec.Shared, spec.SharedScope, spec.Limits.SharedBytes = sharedFolder, "machine", a.Config.SharedGB<<30
	}
	spec.Copies, spec.Limits.CopiesBytes = a.copiesFolder(j)

	proc, err := a.start(ctx, j, folder, runner, spec)
	if errors.Is(err, errAccount) {
		a.doubt()
	}
	if err != nil {
		return notStarted("the runner can't be started", err)
	}
	logf("%s: running", j.Label)
	a.wake()
	code := proc.Wait()
	why := latest().why
	if code != 0 && code != ExitInterrupted {
		logf("%s: the runner ended with %d. Its last words:\n%s", j.Label, code, proc.Tail())
	}
	a.prepared(code != SetupFailed)
	switch code {
	case 0:
		return phaseExited, "done"
	case ExitMisfit:
		a.dontFit(runner)
		detail = errMisfit.Error()
	case SetupFailed: // nothing ran
		detail = "the runner couldn't prepare the job on this machine"
	case ExitUnsafe:
		a.doubt()
		detail = "the machine's sandbox failed its check"
	case ExitNoRelay:
		a.relayGone()
		detail = "the machine has no internet for jobs"
	case ExitShared:
		a.mu.Lock()
		j.sharedFull = true
		a.mu.Unlock()
		detail = "the project's shared folder on the machine was full. It is emptied when no job uses it"
	case ExitImage: // the next job that needs it finds that the file is wrong, and gets it again
		detail = "the image on the machine was damaged"
	case ExitStuck:
		detail = "a process of the job doesn't end"
	case ExitInterrupted:
		detail = "the runner gave the job back"
	default:
		if detail = fmt.Sprintf("the runner ended with %d", code); why == "" {
			return phaseExited, detail
		}
	}
	if why != "" {
		detail = why
	}
	return phaseInterrupted, detail
}

var errAccount = errors.New("the agent needs an account of its own that can't become root")

// start starts the runner under the lock that stop takes: either stop sees the process, or this sees the stop.
func (a *Agent) start(ctx context.Context, j *agentJob, folder, runner string, spec JobSpec) (jobProcess, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err := a.writeStopBy(j.ID, j.machine.over); err != nil {
		return nil, err
	}
	a.sharedUse.change(j.Project)
	proc, err := a.Host.Start(j.ID, folder, runner, spec)
	if err != nil {
		return nil, err
	}
	j.proc, j.runner, j.phase = proc, runner, phaseRunning
	return proc, nil
}

// spec is what every job on these GPUs gets, and what the escape test gets.
func (a *Agent) usableRelays(named []int) []int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.relays.usable(a.Config.Relay, named)
}

func (a *Agent) spec(gpus []GPUDevice, disk int64, relays []int) JobSpec {
	limits := a.Host.Limits(float64(len(gpus)) / float64(a.places()))
	limits.Processes = a.Config.ProcessesPerGPU * int64(len(gpus))
	limits.DiskBytes, limits.DiskReserve = disk, a.Config.ReserveDiskGB<<30
	place := a.place(gpus[0].UUID)
	relay := a.Config.Relay
	all, endpoints := append([]string{relay.Endpoint}, relay.More...), []string{}
	for _, n := range relay.order(relays) {
		endpoints = append(endpoints, all[n])
	}
	if a.models != nil {
		limits.ModelsBytes = a.modelsBytes()
	}
	return JobSpec{Version: jobSpecVersion, Models: a.modelsAt, GPUs: gpus, Limits: limits, SiteNetworks: *a.Config.SiteNetworks, Resolvers: a.Config.Resolvers,
		Relay: RelaySpec{Endpoint: endpoints[0], More: endpoints[1:], PublicKey: relay.PublicKey, KeyFile: a.keys[place].File, Address: relay.Addresses[place]}}
}

// place is a GPU's number among all that Krater may use. A job has the place of its first GPU at the relay.
func (a *Agent) place(uuid string) int {
	n := 0
	for _, m := range a.machines {
		for _, g := range m.GPUs {
			if g.UUID == uuid {
				return n
			}
			n++
		}
	}
	return 0
}

// --- the escape test ---

const (
	proveAgain = time.Hour        // after a hole: a person has to look, and what it was may also pass
	relayAgain = time.Minute      // after no answer from the relay
	testAgain  = 10 * time.Minute // after a test that didn't get to an answer
	proveMax   = 15 * time.Minute
)

// doubt: a job's runner found a protection missing. No job starts until the escape test has passed.
func (a *Agent) doubt() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.proven, a.proveAt, a.relays.passed, a.shells = false, time.Now(), nil, shellProof{}
	a.doubts++
	logf("a job's sandbox failed its check: this machine takes no job until the escape test passes")
}

func (a *Agent) relayGone() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.relayAway, a.proveAt = true, time.Now().Add(relayAgain)
	a.doubts++
	logf("the relay doesn't answer: this machine takes no job until it does")
}

// prepared notes if the job's runner got past its first steps. After one that didn't (a full disk, for example), no job
// comes for 10 minutes, then 20, 40 and 60: else a job could use up all its tries here in minutes.
func (a *Agent) prepared(ok bool) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if ok {
		a.unprepared = 0
		return
	}
	wait := min(10*time.Minute<<min(a.unprepared, 3), time.Hour)
	a.unprepared++
	a.heldUntil = time.Now().Add(wait)
	logf("a job's runner couldn't prepare the job: this machine takes no job for %s", wait)
}

// --- an agent that is too old for Krater's runner ---

var errMisfit = errors.New("the machine's agent and Krater's runner don't fit together: the agent needs an update")

// runnerAgain is how often Krater is asked if it serves another runner.
const runnerAgain = 10 * time.Minute

func (a *Agent) dontFit(runner string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.misfit, a.servedAt = filepath.Base(runner), time.Now()
	logf("KRATER'S RUNNER DOESN'T TAKE JOBS FROM THIS AGENT (version %s), so this machine takes none until Krater has another runner. Update the agent", agentVersion)
}

// otherRunner: Krater has the runner with this sum now. a.mu is held.
func (a *Agent) otherRunner(sha string) {
	if a.misfit != "" && a.misfit != sha {
		logf("Krater has another runner: this machine takes jobs again")
		a.misfit = ""
		go a.wake()
	}
}

// askForRunner looks if Krater serves another runner than the one that doesn't fit. Without a job, no answer names one.
// `done` closes when the look is over; it is nil when there was none to begin.
func (a *Agent) askForRunner(ctx context.Context) (done chan struct{}) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.misfit == "" || time.Since(a.servedAt) < runnerAgain {
		return nil
	}
	a.servedAt, done = time.Now(), make(chan struct{})
	go func() {
		defer close(done)
		path, sha, err := getRunner(ctx, a.HTTP, filepath.Join(a.State, "runners"), a.Config.KraterURL)
		if err != nil {
			return
		}
		_ = os.Remove(path)
		a.mu.Lock()
		defer a.mu.Unlock()
		a.otherRunner(sha)
	}()
	return done
}

// prove runs the escape test when it is due. After a doubt about the sandbox that is when no job is here. After the
// relay was away it can be beside other jobs, with a GPU that is free and that GPU's place at the relay. Without one, the
// relay counts as away until a job ends: only a test shows that it is back.
func (a *Agent) prove(ctx context.Context) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.proving || a.busy != "" {
		return
	}
	server, more, shell := 0, false, false
	if a.proven && !a.relayAway && !a.relays.recheck {
		if server, more = a.relays.untested(a.Config.Relay); !more {
			if shell = a.shells.due(); !shell {
				a.relays.trying = false
				return
			}
			server = a.relays.next(a.Config.Relay)
		}
		if !a.quiet() {
			return
		}
	} else {
		if time.Now().Before(a.proveAt) || (!a.proven && !a.idle()) {
			return
		}
		server = a.relays.next(a.Config.Relay)
		more = a.proven && len(a.Config.Relay.More) > 0 && !a.relays.passed[server]
	}
	taken := a.taken()
	for _, m := range a.machines {
		for _, g := range m.GPUs {
			if !a.proving && !taken[g.UUID] && m.absent == 0 { // a GPU that doesn't answer fails the test for nothing
				a.proving = true
				go a.runProof(ctx, g.GPUDevice, a.doubts, server, more, shell)
			}
		}
	}
}

// The machines' updates look for these in the journal (setup-machine.sh).
const (
	saysHolds  = "the sandbox holds: this machine takes jobs"
	saysUnsafe = "THIS MACHINE CAN'T RUN JOBS SAFELY"
	saysBusy   = "what keeps this machine from jobs: "
)

// runProof runs the escape test over one server of the relay. more: the sandbox itself passed before, over another one.
// shell: it passed, and this is the one with a shell.
func (a *Agent) runProof(ctx context.Context, gpu GPUDevice, doubts, server int, more, shell bool) {
	ctx, cancel := context.WithTimeout(ctx, proveMax)
	defer cancel()
	go func() { // the partner's own use comes first
		for ; ctx.Err() == nil; time.Sleep(time.Second) {
			a.mu.Lock()
			busy := a.busy != ""
			a.mu.Unlock()
			if busy {
				cancel()
			}
		}
	}()
	folder := filepath.Join(a.State, "check")
	removeFolder(folder)
	code := ExitNotReady
	if err := os.Mkdir(folder, 0o700); err != nil {
		logf("the escape test has no folder: %v", err)
	} else {
		spec := a.spec([]GPUDevice{gpu}, 1<<30, []int{server}) // only over this one
		spec.Limits.MemoryBytes, spec.Limits.CPUs, spec.Limits.Processes = min(spec.Limits.MemoryBytes, 2<<30), 1, 512
		logf("running the escape test")
		code = a.Host.Prove(ctx, folder, spec, shell)
		removeFolder(folder)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.proving = false
	if shell {
		if doubts == a.doubts {
			a.shellTested(code, code == ExitInterrupted && ctx.Err() == context.Canceled)
		}
		go a.wake()
		return
	}
	if more && doubts == a.doubts {
		a.serverTested(server, code, code == ExitInterrupted && ctx.Err() == context.Canceled)
		go a.wake()
		return
	}
	// Only what says nothing about the sandbox is named here. All else is a hole, and ends the jobs that run.
	switch {
	case code == 0 && doubts != a.doubts:
		a.proveAt = time.Now() // a job found something after this test began
	case code == 0:
		a.proven, a.relayAway = true, false
		a.relays.pass(server)
		a.relays.failed, a.relays.recheck = 0, false
		logf(saysHolds)
	case code == ExitInterrupted && ctx.Err() == context.Canceled:
		a.proveAt = time.Now()
	case code == ExitNoRelay, code == ExitNoInternet:
		a.relayAway, a.proveAt = true, time.Now().Add(relayAgain)
		a.relays.failed++
		logf("the relay, or the address that says who asks, doesn't answer: this machine takes no job until it does")
	case code == ExitNotReady, code == ExitInterrupted && ctx.Err() == context.DeadlineExceeded:
		a.proveAt = time.Now().Add(testAgain)
		logf("the escape test got to no answer. The next one is in %s", testAgain)
	default:
		a.proven, a.proveAt, a.shells = false, time.Now().Add(proveAgain), shellProof{}
		a.relays.passed, a.relays.recheck = nil, false
		logf(saysUnsafe + ", so it takes none. The lines above say why. The next test is in an hour, or when the agent starts again")
	}
	go a.wake()
}

// shellProof is the result of the escape test with a shell.
type shellProof struct {
	passed, failed bool
	at             time.Time // not before
}

func (p shellProof) due() bool { return !p.passed && !p.failed && !time.Now().Before(p.at) }

// shellTested notes that result. After a hole, the machine's jobs have no shell until the agent starts again. The
// hole may be one that only the shell makes, or one of every job's, which came after the test without a shell. So that
// test runs again now, and until it passes no new job comes. a.mu is held.
func (a *Agent) shellTested(code int, stopped bool) {
	switch {
	case stopped:
		return // the partner's own use came first: again when that is over
	case code == 0:
		a.shells.passed = true
		logf("the sandbox holds with a shell too: jobs here can have one")
	case code == ExitNoRelay, code == ExitNoInternet, code == ExitNotReady, code == ExitInterrupted:
		a.shells.at = time.Now().Add(testAgain)
		logf("the escape test with a shell got to no answer: jobs here have no shell. The next one is in %s", testAgain)
	default:
		a.shells.failed = true
		a.relays.recheck, a.proveAt = true, time.Now()
		logf("THE ESCAPE TEST WITH A SHELL FAILED, so jobs here have no shell until the agent starts again. The lines above say why. The test without a shell runs again now")
	}
	a.relays.trying = false
}

// --- housekeeping ---

const runnerKeep = 7 * 24 * time.Hour

func (a *Agent) liveProjects() map[string]bool {
	out := map[string]bool{}
	for _, j := range a.held(nil) {
		out[j.Project] = out[j.Project] || !j.gone
	}
	return out
}

// clean removes what no job needs any more: runners of old deploys, and shared folders.
func (a *Agent) clean() {
	a.shared.Clean(a.liveProjects)
	a.clusters.Clean(a.liveClusters)
	a.oldModels()
	a.countSharedFolders(a.shared.Names(maxProjects))
	used := map[string]bool{}
	for _, j := range a.held(nil) {
		used[filepath.Base(j.runner)] = true
	}
	files, _ := os.ReadDir(filepath.Join(a.State, "runners"))
	for _, f := range files {
		if info, err := f.Info(); err == nil && !used[f.Name()] && time.Since(info.ModTime()) > runnerKeep {
			_ = os.Remove(filepath.Join(a.State, "runners", f.Name()))
		}
	}
}

func printable(s string) string {
	return strings.Map(func(r rune) rune {
		if r < ' ' || r > '~' {
			return -1
		}
		return r
	}, s)
}
