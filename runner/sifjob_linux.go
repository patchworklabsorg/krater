package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// hostCommand runs the subcommands of a machine that runs SIF files (docs/compute/runner.md "On a provider that runs
// SIF files"). Without a subcommand this program is the runner in a rented container.
func hostCommand(name string, args []string) int {
	switch name {
	case "agent":
		return agentMain(args)
	case "sif-job":
		if len(args) != 1 {
			logf("usage: krater-runner sif-job <job folder>")
			return SetupFailed
		}
		return sifJob(args[0])
	case "net-stage":
		return netStageMain()
	case "guard":
		return guardMain()
	case "command":
		return commandMain()
	case "shell":
		return shellMain(args)
	case "escape-shell":
		if len(args) == 1 {
			return escapeInShell(args[0])
		}
	case "keeper":
		return keeperMain()
	case "sandbox-check":
		return sandboxCheck(args)
	case "hog":
		return hog(args)
	case "escape-sleep":
		return escapeSleep()
	}
	logf("no command %q", name)
	return ExitMisfit
}

func sifJob(folder string) int {
	folder, err := filepath.Abs(folder)
	if err != nil {
		logf("%v", err)
		return SetupFailed
	}
	logf("version %s, on the host", version)
	spec, cfg, err := readJob(folder)
	if err != nil {
		logf("%v", err)
		if errors.Is(err, errMisfit) {
			return ExitMisfit
		}
		return SetupFailed
	}
	files, err := newJailTree(filepath.Join(folder, "data"))
	if err != nil {
		logf("%v", err)
		return SetupFailed
	}
	defer files.Close()
	cfg.Files = files
	if spec.Copies != "" {
		// Room for the copies ends well before the reserve, below which the disk watch gives the machine back.
		spare := func() int64 { return freeBytes(spec.Copies) - 2*spec.Limits.DiskReserve }
		if cfg.Copies, err = newCopyStore(spec.Copies, spec.Limits.CopiesBytes, spare); err != nil {
			logf("this machine keeps no copies of checkpoints: %v", oneLine(err))
		} else {
			defer cfg.Copies.files.Close()
		}
	}

	if spec.Shared != "" {
		spare := func() int64 { return freeBytes(spec.Shared) - 2*spec.Limits.DiskReserve }
		if keep, err := newFileKeep(spec.Shared, spec.Limits.SharedBytes/10*8, spare); err != nil {
			journalf("no files are kept for later jobs: %v", oneLine(err))
		} else {
			cfg.Keep = keep
			defer keep.Close()
		}
	}

	view := ""
	if spec.Models != "" {
		spare := func() int64 { return freeBytes(spec.Models) - 2*spec.Limits.DiskReserve }
		view = filepath.Join(folder, "models")
		if err := os.MkdirAll(view, 0o700); err != nil {
			logf("%v", err)
			return SetupFailed
		}
		if store, err := openStore(spec.Models, view, spec.Limits.ModelsBytes, spare); err != nil {
			journalf("the machine's models can't be used: %v", oneLine(err))
		} else {
			cfg.Models = store
			defer store.Close()
		}
	}

	exe, err := os.Executable()
	if err != nil {
		logf("%v", err)
		return SetupFailed
	}
	box := &apptainerBox{
		Exe: exe, SIF: spec.SIF, Data: filepath.Join(folder, "data"), Work: filepath.Join(folder, "work"),
		Run: filepath.Join(folder, "run"), Shared: spec.Shared, Models: view, GPUs: spec.GPUs, Cgroup: cgroup(spec.Cgroup),
		Limits: spec.Limits, Site: spec.SiteNetworks, Resolvers: spec.Resolvers,
	}
	if spec.Shared != "" {
		box.SharedEnv = []string{"KRATER_SHARED_DIR=" + sharedPath, "KRATER_SHARED_SCOPE=" + spec.SharedScope,
			"KRATER_SHARED_GB=" + strconv.FormatInt(spec.Limits.SharedBytes>>30, 10)}
	}
	box.Check = func() error { return checkImage(spec, box.isAborted) }
	cfg.Sandbox = box
	code := runInBox(folder, spec, cfg, box)
	if err := box.Close(); err != nil {
		logf("%v", err)
		return ExitStuck
	}
	return code
}

func runInBox(folder string, spec *JobSpec, cfg Config, box *apptainerBox) int {
	stops := make(chan StopRequest, 1)
	cfg.Stops = stops
	stop := func(req StopRequest) {
		select {
		case stops <- req:
		default: // it is stopping already
		}
		box.Abort() // if its command doesn't run yet, it never does
	}
	deadline := filepath.Join(folder, "stop-by")
	box.Lost = func(why string) { stop(StopRequest{Why: "stopping the command: " + why, Interrupted: true}) }
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		<-signals
		// The agent's time for a stop is stopLead. When the machine must be clear sooner than that, the job has no
		// time for its grace; otherwise it may have it within stopLead (killBy).
		end, grace := time.Now().Add(stopLead), true
		if by, err := readDeadline(deadline); err == nil && by.Before(end) {
			end, grace = by, false
		}
		stop(StopRequest{Why: "stopping the command: this machine is needed", Interrupted: true, By: end, Grace: grace})
	}()
	go watchDeadline(deadline, stop)

	// The sandbox proves itself before Krater hears that the job started: a machine that can't protect itself, or that
	// has no internet for the job, never takes one.
	refused := func(err error) int {
		switch {
		case errors.Is(err, errAborted):
			return ExitInterrupted
		case errors.Is(err, errNoRelay):
			logf("%v", err)
			return ExitNoRelay
		case errors.Is(err, errBadImage):
			journalf("%v", err)
			return ExitImage
		case errors.Is(err, errShared):
			journalf("%v", err)
			return ExitShared
		}
		logf("this machine can't run jobs safely, so it runs none: %v", err)
		return ExitUnsafe
	}
	var err error
	if box.Relay, err = openRelay(spec.Relay); err != nil {
		return refused(err)
	}
	defer box.Relay.Close()
	disk := &diskWatch{limits: spec.Limits, folder: folder, shared: spec.Shared, models: box.Models != "", box: box.Cgroup.child("box"), stop: stop,
		kill: func() { box.Kill(nil) }}
	if keep, ok := cfg.Keep.(*fileKeep); ok {
		disk.relieve = keep.relieve
	}
	for _, check := range []func() error{box.Check, box.preflight, disk.checkShared} {
		if err := check(); err != nil {
			return refused(err)
		}
	}
	done := make(chan struct{})
	defer close(done)
	go disk.run(done)

	gpus := jobGPUs(spec.GPUs)
	cfg.Metrics = NewMetrics(gpus.nvidia, withTransfers(box.netTotals, transfers.Totals))
	cfg.Metrics.Cgroup, cfg.Metrics.DiskPath, cfg.Metrics.Disk = string(box.Cgroup.child("box")), "", disk.use
	code, err := Run(context.Background(), cfg, apiClient(), jobStorageClient(), gpus.use)
	switch {
	case errors.Is(err, errInterrupted):
		return ExitInterrupted
	case errors.Is(err, errUnsafe):
		return refused(err)
	case errors.Is(err, errNoNetwork): // Krater gives the job to another machine
		logf("%v", err)
		return SetupFailed
	case errors.Is(err, errTold): // the job's own fault, or Krater's stop before it ran. This program did its work
		logf("the job ended: %v", err)
		return 0
	case err != nil:
		logf("%v", err)
		return 1
	}
	logf("done (exit code %d)", code)
	return 0 // Krater knows the command's own code; the agent only learns that the job ended
}

func readSpec(folder string) (*JobSpec, error) {
	var spec JobSpec
	data, err := os.ReadFile(filepath.Join(folder, "job.json"))
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(data, &spec); err != nil {
		return nil, fmt.Errorf("job.json: %w", err)
	}
	if spec.Version != jobSpecVersion {
		return nil, fmt.Errorf("%w: job.json has version %d, not %d", errMisfit, spec.Version, jobSpecVersion)
	}
	if spec.Shared != "" && (spec.SharedScope != "machine" || spec.Limits.SharedBytes < 1<<20) {
		return nil, errors.New("job.json: a shared folder has shared_scope `machine` and a limit in shared_bytes. A folder on a network isn't supported: a job could read there which server it is from")
	}
	return &spec, nil
}

// checkImage: only the right file can be the job's own fault. An error of reading it is this machine's.
func checkImage(spec *JobSpec, aborted func() bool) error {
	f, err := os.Open(spec.SIF)
	if err != nil {
		return fmt.Errorf("%w: %w", errBadImage, err)
	}
	defer f.Close()
	if info, err := f.Stat(); err != nil || info.Size() != spec.SIFBytes {
		return fmt.Errorf("%w: its size is wrong", errBadImage)
	}
	sum := sha256.New()
	for {
		if aborted() {
			return errAborted
		}
		if _, err := io.CopyN(sum, f, 64<<20); errors.Is(err, io.EOF) {
			break
		} else if err != nil {
			return fmt.Errorf("%w: %w", errBadImage, err)
		}
	}
	if hex.EncodeToString(sum.Sum(nil)) != spec.SIFSHA256 {
		return fmt.Errorf("%w: its hash is wrong", errBadImage)
	}
	return nil
}

func readJob(folder string) (*JobSpec, Config, error) {
	var cfg Config
	spec, err := readSpec(folder)
	if err != nil {
		return nil, cfg, err
	}
	env := map[string]string{}
	data, err := os.ReadFile(filepath.Join(folder, "env.json"))
	if err != nil {
		return nil, cfg, err
	}
	if err := json.Unmarshal(data, &env); err != nil {
		return nil, cfg, errors.New("env.json can't be read") // not the error: it can quote the file
	}
	in := func(parts ...string) string { return filepath.Join(append([]string{folder}, parts...)...) }
	cfg = Config{
		RunnerURL: env["KRATER_RUNNER_URL"], Token: env["KRATER_JOB_TOKEN"],
		CheckpointDir: in("data", "checkpoints"), OutputDir: in("data", "outputs"), InputDir: in("data", "inputs"),
		StateDir: in("state"), LogDir: in("state", "logs"),
	}
	if cfg.RunnerURL == "" || cfg.Token == "" {
		return nil, cfg, errors.New("env.json has no KRATER_RUNNER_URL or KRATER_JOB_TOKEN")
	}
	if info, err := os.Stat(folder); err != nil || info.Mode().Perm()&0o077 != 0 {
		return nil, cfg, errors.New("others can open the job's folder")
	}
	for _, dir := range []string{"data", "work", "state", "run"} {
		if err := os.Mkdir(in(dir), 0o700); err != nil && !errors.Is(err, fs.ErrExist) {
			return nil, cfg, err
		}
	}
	return spec, cfg, nil
}

func readDeadline(path string) (time.Time, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return time.Time{}, err
	}
	return time.Parse(time.RFC3339, strings.TrimSpace(string(data)))
}

// watchDeadline stops the job in time for the moment in the stop-by file, which the agent keeps current. It works
// without the agent and without Krater. The agent ends whatever is left at that moment.
func watchDeadline(path string, stop func(StopRequest)) {
	unread := 0
	for ; ; time.Sleep(time.Second) {
		by, err := readDeadline(path)
		if err != nil {
			if unread++; unread < 10 {
				continue
			}
			by = time.Now().Add(stopLead)
		} else {
			unread = 0
		}
		if !time.Now().Before(by.Add(-stopLead)) {
			if late := time.Now().Add(time.Minute); by.Before(late) {
				by = late // it was needed at once: time for a last look at the checkpoints all the same
			}
			stop(StopRequest{Why: "stopping the command: this machine is needed", Interrupted: true, By: by})
			return
		}
	}
}

// boxGPUs reads the job's own GPUs, by their driver's names, and numbers them as the job sees them.
type boxGPUs struct{ uuids []string }

func jobGPUs(gpus []GPUDevice) boxGPUs {
	var b boxGPUs
	for _, g := range gpus {
		b.uuids = append(b.uuids, g.UUID)
	}
	return b
}

func (b boxGPUs) query(ctx context.Context, fields string) string {
	if len(b.uuids) == 0 {
		return ""
	}
	ctx, cancel := context.WithTimeout(ctx, gpuToolTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, nvidiaSMIPath, "--id="+strings.Join(b.uuids, ","), "--query-gpu="+fields,
		"--format=csv,noheader,nounits")
	cmd.WaitDelay = time.Second
	out, _ := cmd.Output()
	return string(out)
}

func (b boxGPUs) use() (float64, bool) {
	return meanOfLines(b.query(context.Background(), "utilization.gpu"))
}

func (b boxGPUs) nvidia(ctx context.Context) []gpuReading {
	gpus := parseNvidia(b.query(ctx, nvidiaQuery))
	for i := range gpus {
		gpus[i].Index = i
	}
	return gpus
}
