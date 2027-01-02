// Command krater-runner runs a Krater Compute job on a rented Vast machine.
//
// Krater's bootstrap script downloads it, checks its sha256 and starts it. It then:
//
//  1. tells Krater it started (POST /runner/v1/start) and learns the command and whether this is a resume;
//  2. restores the job's checkpoints into $KRATER_CHECKPOINT_DIR;
//  3. runs the member's command with `sh -c`;
//  4. sends a heartbeat every minute with the GPU use it samples from nvidia-smi and the container's network use
//     (netcount.go), and stops the command when Krater says so; beside it, uploads a record a minute of the
//     machine's CPU, memory, disk, network and NVIDIA, AMD or Intel GPUs, mean and peak (metrics.go, gpus.go),
//     holding them while Krater is unreachable;
//  5. uploads changed checkpoints on a timer, and checkpoints and outputs when the command exits; the command's
//     output (and the runner's own lines) go to the job's log, uploaded every minute, which its team reads in Krater;
//  6. reports the exit code. Krater then destroys the machine.
//
// A box runs no command: the runner restores /workspace from the box's workspace, saves it every 10 minutes and when
// Krater asks before a stop, reports each save or why it failed (POST /runner/v1/workspace/saved, /save-failed), and
// uploads its own log lines as the box's log (box.go).
//
// The runner is not the container's main process: the bootstrap shell is, and it waits forever after the runner
// returns, because Vast restarts a container whose main process exits (and keeps billing). Only Krater ends a machine,
// except that after hours without an answer from Krater the runner stops it (selfstop.go). Where the provider frees
// the machine when the job's process ends (a batch slot), /start says `lifecycle.on_exit: "exit"`: the runner then
// returns the job's exit code after the final upload, the bootstrap doesn't wait, and the self-stop switch is off.
//
// On a machine that runs SIF files (partner compute) the runner is not in the command's container but on the host, and
// starts the command in a sandbox: `krater-runner sif-job` (sifjob_linux.go, docs/compute/runner.md).
//
// It holds one secret, the instance's runner token ($KRATER_JOB_TOKEN, or the file $KRATER_JOB_TOKEN_FILE names where
// the provider can't put it in the environment), which works for this instance only. Storage is reached only through
// presigned URLs Krater hands out for this job.
package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

var version = "dev"

func logf(format string, args ...any) { log.Printf("krater-runner: "+format, args...) }

// journalf is for the machine's own journal and never goes to a job's log: errors of this machine can have its paths.
func journalf(format string, args ...any) {
	log.New(&scrubWriter{w: os.Stderr}, "", log.LstdFlags|log.LUTC).Printf("krater-runner: "+format, args...)
}

// processStart is about when this program started.
var processStart = time.Now()

// Config is what the runner reads from its environment.
type Config struct {
	RunnerURL     string
	Token         string
	CheckpointDir string
	OutputDir     string
	InputDir      string
	WorkspaceDir  string
	Home          string
	ProcNet       string
	// Where a box's login shells read the project's secrets from.
	SecretsProfile string
	// Where the job's output log is kept before upload; blank means a krater-logs folder in the temp directory.
	LogDir string
	// The runner's own state on the container's disk, which a restart on the same machine keeps (selfstop.json,
	// net.json, checkpoints-uploaded.json); blank keeps none.
	StateDir string
	// The dead-man switch main runs beside the job (selfstop.go); nil in tests that don't need it.
	SelfStop *SelfStop
	// The machine's resource use, uploaded beside the job (metrics.go); nil in tests that don't need it.
	Metrics *Metrics
	// Called with Krater's answer to /start, before anything else is done with it; optional.
	OnStart func(*StartInfo)
	// With a Sandbox the runner is on the host, outside the command's container (sandbox.go): Files keeps it inside
	// the job's folder, the command gets none of the runner's own environment, and its output goes only to the job's
	// log. All nil in a rented container.
	Sandbox Sandbox
	Files   tree
	Stops   <-chan StopRequest
	Keep    fileKeeper // keeps large files for the project's next job; nil: nothing does
	Models  fileKeeper // keeps public models for any project's jobs; nil: they are kept in Keep
	Copies  *copyStore // where a cluster's machine keeps copies of checkpoints; nil: nowhere
}

func configFromEnv() (Config, error) {
	cfg := Config{
		RunnerURL:      os.Getenv("KRATER_RUNNER_URL"),
		Token:          os.Getenv("KRATER_JOB_TOKEN"),
		CheckpointDir:  envOr("KRATER_CHECKPOINT_DIR", "/krater/checkpoints"),
		OutputDir:      envOr("KRATER_OUTPUT_DIR", "/krater/outputs"),
		InputDir:       envOr("KRATER_INPUT_DIR", "/krater/inputs"),
		WorkspaceDir:   envOr("KRATER_WORKSPACE_DIR", "/workspace"),
		Home:           envOr("HOME", "/root"),
		ProcNet:        "/proc/net",
		SecretsProfile: "/etc/profile.d/krater-secrets.sh",
	}
	// A file wins over the variable: a provider that can't put the token in the environment (where every process on
	// the machine could read it, or its job list shows it) delivers it as a file instead.
	if path := os.Getenv("KRATER_JOB_TOKEN_FILE"); path != "" {
		data, err := os.ReadFile(path)
		if err != nil {
			return cfg, fmt.Errorf("can't read the runner token from KRATER_JOB_TOKEN_FILE: %w", err)
		}
		cfg.Token = strings.TrimSpace(string(data))
		if cfg.Token == "" {
			return cfg, fmt.Errorf("KRATER_JOB_TOKEN_FILE (%s) is empty", path)
		}
	}
	if cfg.RunnerURL == "" || cfg.Token == "" {
		return cfg, errors.New("KRATER_RUNNER_URL and KRATER_JOB_TOKEN (or KRATER_JOB_TOKEN_FILE) must be set")
	}
	return cfg, nil
}

// SetupFailed is the exit code the runner reports when it can't prepare the machine (it couldn't make its
// directories), so Krater ends the job at once instead of waiting for a heartbeat deadline.
const SetupFailed = 125

// mkdirAll is os.MkdirAll; tests replace it to refuse a path as a non-root user would be refused.
var mkdirAll = os.MkdirAll

// usableDir makes `dir` and returns it or, when the image's user may not create it (a non-root USER can't make
// /krater), the same name under the first of `fallbackBases` where it can be made.
func usableDir(dir string, fallbackBases ...string) (string, error) {
	err := mkdirAll(dir, 0o755)
	if err == nil {
		return dir, nil
	}
	if !errors.Is(err, fs.ErrPermission) {
		return "", err
	}
	tried := []string{dir}
	for _, base := range fallbackBases {
		alt := filepath.Join(base, "krater", filepath.Base(dir))
		if err = mkdirAll(alt, 0o755); err == nil {
			logf("this user can't create %s; using %s", dir, alt)
			return alt, nil
		}
		tried = append(tried, alt)
	}
	return "", fmt.Errorf("can't create %s: %w", strings.Join(tried, " or "), err)
}

// fallbackBases is where usableDir looks when the user can't make a directory: HTCondor's scratch directory for the
// job when there is one (it is the job's own, and HTCondor cleans it up), then the temp directory.
func fallbackBases() []string {
	if scratch := os.Getenv("_CONDOR_SCRATCH_DIR"); scratch != "" {
		return []string{scratch, os.TempDir()}
	}
	return []string{os.TempDir()}
}

// stateDir is where the runner keeps its own state ($KRATER_STATE_DIR, /krater/state by default). On a fresh slot
// (an HTCondor job evicted and run again elsewhere) it is empty: the runner then restores from storage, as a later
// attempt on another machine does.
func stateDir() (string, error) {
	return usableDir(envOr("KRATER_STATE_DIR", "/krater/state"), fallbackBases()...)
}

func envOr(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	if len(os.Args) > 1 {
		os.Exit(hostCommand(os.Args[1], os.Args[2:]))
	}
	logf("version %s", version)
	cfg, err := configFromEnv()
	if err != nil {
		logf("%v", err)
		os.Exit(SetupFailed)
	}
	cfg.SelfStop = NewSelfStop(&http.Client{Timeout: 60 * time.Second})
	if dir, err := stateDir(); err != nil {
		logf("nowhere to keep the self-stop settings: %v", err)
	} else {
		cfg.StateDir = dir
		cfg.SelfStop.StatePath = filepath.Join(dir, "selfstop.json")
		if cfg.SelfStop.Load() {
			// The container restarted on the same machine: until /start answers, stop as Krater last said.
			logf("restarted: using the self-stop settings Krater gave the last run")
		}
	}
	go cfg.SelfStop.Run(context.Background(), time.Minute)
	net := &NetCounter{Path: "/proc/net/dev", NSPath: "/proc/self/ns/net"}
	if cfg.SelfStop.StatePath != "" {
		net.StatePath = filepath.Join(filepath.Dir(cfg.SelfStop.StatePath), "net.json")
		net.Load()
	}
	netSample = net.Sample
	gpus := NewGPUs()
	cfg.Metrics = NewMetrics(gpus.Read, net.Sample)
	os.Exit(runAndFinish(context.Background(), cfg, apiClient(), jobStorageClient(),
		nvidiaSMI, func() { select {} }))
}

// runAndFinish runs the job, then returns its exit code where /start said the provider frees the machine when the
// runner exits, and otherwise calls `wait` (forever, in main) so the dead-man switch stays up: if Krater never comes
// to end this machine, it stops itself.
func runAndFinish(ctx context.Context, cfg Config, apiHTTP, storageHTTP *http.Client, gpu func() (float64, bool),
	wait func()) int {
	var info *StartInfo
	cfg.OnStart = func(i *StartInfo) { info = i }
	code, err := Run(ctx, cfg, apiHTTP, storageHTTP, gpu)
	if err != nil {
		logf("%v", err)
	}
	switch {
	case cfg.SelfStop.Fired():
		logf("done; the machine is stopping itself")
	case info.ExitsWhenDone():
		logf("done (exit code %d); exiting, and the provider frees this machine", code)
		return code
	default:
		logf("done (exit code %d); Krater stops this machine", code)
	}
	wait()
	return code
}

// storageClient is the agent's HTTP client for presigned storage URLs: newTransport, keeping as many idle
// connections to storage as files go up or down at once (the default keeps 2, so most transfers would open a new
// TLS connection). A job's is jobStorageClient.
func storageClient() *http.Client {
	transport := newTransport()
	transport.MaxIdleConnsPerHost = transferWorkers
	return &http.Client{Transport: transport}
}

// whileRestoring runs fn, sending a heartbeat every `every` meanwhile: restoring thousands of files can take longer
// than Krater waits for a heartbeat (heartbeat_timeout_minutes), and it would take the runner for lost.
func whileRestoring(ctx context.Context, api *API, every time.Duration, fn func()) {
	whileBusy(ctx, api, every, "restoring", fn)
}

// whileSaving is whileRestoring for the uploads after the command ended. Large results on a slow line take longer than
// Krater waits too, and it would then fail a job that had finished and destroy its machine before they were saved.
func whileSaving(ctx context.Context, api *API, every time.Duration, fn func()) {
	whileBusy(ctx, api, every, "saving", fn)
}

func whileBusy(ctx context.Context, api *API, every time.Duration, phase string, fn func()) {
	done := make(chan struct{})
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		ticker := time.NewTicker(every)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				beat := map[string]any{"phase": phase}
				addArriving(beat)
				if _, err := api.HeartbeatReply(ctx, beat); err != nil {
					logf("heartbeat while %s failed: %v", phase, err)
				}
			}
		}
	}()
	fn()
	close(done)
	<-stopped
}

// How long a restore is tried again after a storage or network error. A resumed job without its checkpoints would start
// from nothing and save over the good ones, so it waits longest; a box is usable meanwhile, and its saves go on trying
// (pushWorkspace).
var (
	checkpointRestoreWindow = 30 * time.Minute
	inputRestoreWindow      = 10 * time.Minute
	workspaceRestoreWindow  = 2 * time.Minute
)

// restoreFully restores `s`, trying again for up to `window` where that can help: not when Krater refused the
// request itself (the job's inputs were deleted), and not when this machine can't take the files (its disk is full).
// What an earlier try brought back isn't downloaded again. It returns how many files came.
func restoreFully(ctx context.Context, s *Syncer, window time.Duration) (int, error) {
	total := 0
	var final error
	err := retry(ctx, window, func() error {
		n, err := s.Restore(ctx)
		total += n
		var local *fs.PathError
		if errors.Is(err, errRejected) || errors.Is(err, errOutsideJail) || errors.As(err, &local) {
			final = err
			return nil
		}
		return err
	})
	if final != nil {
		err = final
	}
	return total, err
}

// setupFailed tells Krater the job couldn't start on this machine, and why. Nothing when Krater refused the token:
// the job ended already.
func setupFailed(ctx context.Context, api *API, what string, err error) (int, error) {
	logf("%s failed: %v", what, err)
	var denied *ErrDenied
	if !errors.As(err, &denied) {
		// For the job's team, who must not learn where a partner's machine is.
		why := scrub(fmt.Sprintf("%s failed: %v", what, err))
		_ = retry(ctx, 10*time.Minute, func() error { return api.ExitSetupFailed(ctx, why) })
	}
	return SetupFailed, fmt.Errorf("%s: %w", what, err)
}

// Run does the whole job and returns the command's exit code. `apiHTTP` and `storageHTTP` are separate clients:
// storage requests can take far longer than API calls.
func Run(whole context.Context, cfg Config, apiHTTP, storageHTTP *http.Client, gpu func() (float64, bool)) (int, error) {
	if cfg.Sandbox != nil {
		scrubJournal() // for good: what this program logs after the job is about the job too
	}
	api := &API{BaseURL: cfg.RunnerURL, Token: cfg.Token, HTTP: apiHTTP}
	code, err := run(whole, cfg, api, storageHTTP, gpu)
	if err != nil && api.exited.Load() {
		err = fmt.Errorf("%w: %w", errTold, err)
	}
	if cfg.Sandbox != nil && err != nil {
		err = scrubbedError{err}
	}
	return code, err
}

func run(whole context.Context, cfg Config, api *API, storageHTTP *http.Client, gpu func() (float64, bool)) (int, error) {
	fallbacks := fallbackBases()
	if cfg.Sandbox != nil {
		fallbacks = nil // every job of the site shares the machine's temp folder
		if cfg.LogDir == "" || cfg.Files == nil {
			return SetupFailed, errors.New("a sandboxed job needs a log folder and a jailed file tree of its own")
		}
	}
	// A stop from outside ends the setup at once, and once the command runs, stops that.
	ctx, cancelSetup := context.WithCancel(whole)
	defer cancelSetup()
	uploads, cancelUploads := context.WithCancel(whole)
	defer cancelUploads()
	stops := watchStops(cfg.Stops, cancelSetup, cancelUploads)
	defer stops.close()
	// giveUp ends the job without a run of its command.
	giveUp := func(why error) (int, error) {
		if err := retry(uploads, time.Minute, func() error { return api.Exit(uploads, SetupFailed, nil) }); err != nil {
			logf("could not report that the job can't run: %v", err)
		}
		return SetupFailed, why
	}
	// stopped says what to return when a stop came before the command ran. Without this a stop during a restore would
	// start the command without its checkpoints, and it would save new ones over them.
	stopped := func() (int, error) {
		req := stops.request()
		if req == nil {
			return 0, nil
		}
		if req.Interrupted {
			if req.Shared {
				if why := api.SharedFull(uploads); why != "" {
					return giveUp(errors.New(why))
				}
			}
			return ExitInterrupted, errInterrupted
		}
		return giveUp(errors.New(req.Why))
	}
	if cfg.SelfStop != nil {
		api.Contact = cfg.SelfStop.Contact
	}
	var info *StartInfo
	first := time.Now()
	before := Preparing{SetupSeconds: int(first.Sub(processStart).Seconds())}
	err := retryWithin(ctx, 10*time.Minute, startWait, func() error {
		var err error
		before.WaitedSeconds = int(time.Since(first).Seconds())
		info, err = api.Start(ctx, before)
		before.Tries, before.Failed = before.Tries+1, failedHow(err)
		return err
	})
	if code, err := stopped(); err != nil {
		return code, err
	}
	if err != nil {
		return -1, fmt.Errorf("could not start: %w", err)
	}
	logf("job %s, attempt %d, resumed=%v", info.JobID, info.Attempt, info.Resumed)
	if cfg.OnStart != nil {
		cfg.OnStart(info)
	}
	cfg.SelfStop.Configure(info)
	if cfg.Metrics != nil {
		// Until Krater refuses the token: after the job ends too, while the machine waits to be destroyed.
		go cfg.Metrics.Run(whole, api)
	}

	for _, dir := range []*string{&cfg.CheckpointDir, &cfg.OutputDir} {
		usable, err := usableDir(*dir, fallbacks...)
		if err != nil {
			return setupFailed(ctx, api, "making the job's folders", err)
		}
		*dir = usable
	}
	checkpoints := NewSyncer(api, "checkpoints", cfg.CheckpointDir, storageHTTP)
	checkpoints.Files = cfg.Files
	if cfg.StateDir != "" {
		// Not in the checkpoint folder: the member's code reads it (an emptiness check, the newest file).
		checkpoints.StampPath = filepath.Join(cfg.StateDir, "checkpoints-uploaded.json")
	}
	if info.Cluster != nil {
		checkpoints.Steps, checkpoints.Later = true, info.Cluster.Fetches
	} else if info.FreesCheckpoints {
		checkpoints.Rotation = &rotation{}
	}
	outputs := NewSyncer(api, "outputs", cfg.OutputDir, storageHTTP)
	outputs.Files = cfg.Files
	beatEvery := seconds(info.HeartbeatSeconds, 60)
	var restored int
	var restoreErr error
	whileRestoring(ctx, api, beatEvery, func() {
		if info.Resumed {
			restored, restoreErr = restoreFully(ctx, checkpoints, checkpointRestoreWindow)
		} else {
			restored, restoreErr = checkpoints.Restore(ctx) // a first run: nothing is stored yet
		}
	})
	if code, err := stopped(); err != nil {
		return code, err // the stop ended the restore: that isn't a failed one
	}
	switch {
	case restoreErr != nil && info.Resumed && info.Kind != "box":
		// Not started without them: the command would begin again from nothing, and its first save would replace the
		// stored checkpoints. They stay as they are, on the job's page.
		return setupFailed(ctx, api, "restoring the job's checkpoints", restoreErr)
	case restoreErr != nil:
		logf("restoring checkpoints failed: %v", restoreErr)
	case restored > 0:
		logf("restored %d checkpoint files", restored)
	}
	var large, there []*jobFiles // what is still to come, and what came
	modelDir := filepath.Join(filepath.Dir(cfg.InputDir), "model")
	if info.Model != nil {
		var model *jobFiles
		dir, err := usableDir(modelDir, fallbacks...)
		if err == nil {
			modelDir = dir
			whileRestoring(ctx, api, beatEvery, func() { model, err = jobModel(ctx, api, info, dir, cfg.Files, storageHTTP, cfg.Keep, cfg.Models) })
		}
		if code, err := stopped(); err != nil {
			return code, err
		}
		if err != nil {
			return setupFailed(ctx, api, "getting the job's model", err)
		}
		large = append(large, model)
	}
	if info.Inputs {
		// The job asked for project inputs: without them it would run (and bill) for nothing, so it fails instead.
		var code int
		var err error
		whileRestoring(ctx, api, beatEvery, func() { large, code, err = restoreInputs(ctx, api, &cfg, info, storageHTTP, fallbacks, large) })
		if code, err := stopped(); err != nil {
			return code, err
		}
		if err != nil {
			return code, err
		}
	}

	if info.Cluster == nil || !info.Cluster.Fetches {
		for _, files := range large {
			var err error
			whileRestoring(ctx, api, beatEvery, func() { err = files.alone(ctx) })
			if code, err := stopped(); err != nil {
				return code, err
			}
			if err != nil {
				return setupFailed(ctx, api, "getting "+files.what, err)
			}
		}
		large, there = nil, large
	}

	if cfg.Sandbox != nil && (info.Kind == "box" || info.Command == "") {
		_ = api.Exit(ctx, SetupFailed, nil)
		return SetupFailed, errors.New("this machine runs jobs with a command only")
	}
	if info.Kind == "box" {
		// A box runs no command, but the runner's own lines (restores, saves, why a save failed) go to the box's log,
		// uploaded every minute, so its team and admins can read them in Krater.
		if logs, closeLog := boxLog(cfg, info, api, storageHTTP); logs != nil {
			defer closeLog()
			go syncLoop(ctx, logs, seconds(info.LogSyncSeconds, 60))
		}
		if cfg.SecretsProfile != "" {
			if err := writeSecretsProfile(cfg.SecretsProfile, info.Secrets); err != nil {
				logf("could not write the project's secrets for login shells: %v", err)
			} else if n := len(secretEnv(info.Secrets)); n > 0 {
				logf("%d project secrets for login shells", n)
			}
		}
		if err := writeAuthorizedKeys(cfg.Home, info.SSHKeys); err != nil {
			logf("could not write authorized_keys: %v", err)
		} else {
			logf("installed %d SSH keys", len(info.SSHKeys))
		}
		workspaceDir, err := usableDir(cfg.WorkspaceDir, fallbackBases()...)
		if err != nil {
			return setupFailed(ctx, api, "making the workspace folder", err)
		}
		cfg.WorkspaceDir = workspaceDir
		workspace := NewSyncer(api, "workspace", cfg.WorkspaceDir, storageHTTP)
		workspace.Manifest = true
		whileRestoring(ctx, api, beatEvery, func() {
			if n, err := restoreFully(ctx, workspace, workspaceRestoreWindow); err != nil {
				logf("restoring /workspace failed: %v", err)
			} else if n > 0 {
				logf("restored %d workspace files", n)
			}
		})
		runBox(ctx, api, info, workspace, gpu, cfg.ProcNet, cfg.Home)
		return 0, nil
	}
	if info.Command == "" {
		heartbeatLoop(ctx, api, seconds(info.HeartbeatSeconds, 60), gpu, nil, nil)
		return 0, nil
	}

	stdout, stderr := io.Writer(os.Stdout), io.Writer(os.Stderr)
	if cfg.Sandbox != nil {
		stdout, stderr = io.Discard, io.Discard // the job's output doesn't belong in the machine's own journal
	}
	logDir := cfg.LogDir
	if logDir == "" {
		logDir = filepath.Join(fallbackBases()[0], "krater-logs")
	}
	var logs *Syncer
	if out, err := newLogFile(logDir, info.Attempt, LogMaxBytes); err != nil {
		if cfg.Sandbox != nil {
			_ = api.Exit(ctx, SetupFailed, nil)
			return SetupFailed, fmt.Errorf("can't keep the job's log: %w", err)
		}
		logf("can't save the command's output for Krater: %v", err)
	} else {
		defer out.Close()
		previous := log.Writer()
		own := io.Writer(out)
		if cfg.Sandbox != nil {
			own = &scrubWriter{w: out}
		}
		log.SetOutput(io.MultiWriter(previous, own))
		defer log.SetOutput(previous)
		stdout, stderr = io.MultiWriter(stdout, out), io.MultiWriter(stderr, out)
		logs = NewSyncer(api, "logs", logDir, storageHTTP)
	}
	if info.Model != nil && info.Model.Note != "" {
		logf("%s", info.Model.Note)
	}
	for _, files := range there {
		logf("%s", files.said)
	}
	var team *clusterTeam
	if info.Cluster != nil {
		box, ok := cfg.Sandbox.(clusterSandbox)
		if !ok {
			return setupFailed(ctx, api, "starting with the other machines", errors.New("this machine runs jobs on their own only"))
		}
		team = &clusterTeam{api: api, info: *info.Cluster, box: box, checkpoints: checkpoints, resumed: info.Resumed}
		if info.Cluster.Fetches {
			team.copies, team.files, team.waits = cfg.Copies, large, info.Model != nil
			checkpoints.MayGo = team.mayGo
			box.Linked(team.meet)
			defer team.keepOwn() // after the last uploads
		}
		api.Cluster = team
	}
	if info.Shell != nil && info.Shell.Offered {
		if box, ok := cfg.Sandbox.(interface{ OfferShell(*shellHost) }); !ok {
			logf("this machine can't have a shell in a job, so this one has none")
		} else if shell, err := newShellHost(api); err != nil {
			logf("this job has no shell: %v", err)
		} else {
			box.OfferShell(shell)
			api.Shell = shell
		}
	}
	secrets := secretEnv(info.Secrets)
	if len(secrets) > 0 {
		logf("%d project secrets in the command's environment", len(secrets))
	}
	inJob := func(dir string) string { return dir }
	env := os.Environ()
	if cfg.Sandbox != nil {
		inJob = cfg.Sandbox.Path
		env = []string{"KRATER_JOB_ID=" + info.JobID, fmt.Sprintf("KRATER_ATTEMPT=%d", info.Attempt)}
	}
	env = append(append(env, secrets...),
		"KRATER_RESUMED="+boolEnv(info.Resumed),
		"KRATER_CHECKPOINT_DIR="+inJob(cfg.CheckpointDir),
		"KRATER_OUTPUT_DIR="+inJob(cfg.OutputDir),
		"KRATER_INPUT_DIR="+inJob(cfg.InputDir),
	)
	if info.Model != nil {
		env = append(env, modelEnv(info, inJob(modelDir))...)
	}
	if info.SmokeSeconds > 0 {
		env = append(env, "KRATER_SMOKE=1")
	}
	// Python buffers stdout when it isn't a terminal, so a job's log would stay empty for minutes and then arrive in
	// a block. Unbuffered unless the job or image says otherwise.
	if !hasEnv(env, "PYTHONUNBUFFERED") {
		env = append(env, "PYTHONUNBUFFERED=1")
	}
	setup := ctx // ends with a stop from outside, while no command runs
	// Set when the smoke test's timer was what stopped the command: its exit code is then the stop's, not a failure.
	var smokeStopped atomic.Bool
	// The same for the job's max runtime or spend cap.
	var limitStopped atomic.Bool
	if info.SmokeSeconds <= 0 {
		speed := &uploadSpeed{}
		checkpoints.Speed, outputs.Speed = speed, speed
		api.Limit = &limitClock{syncers: []*Syncer{checkpoints, outputs}, speed: speed}
	}
	loops, cancelLoops := context.WithCancel(whole)
	var wg sync.WaitGroup
	defer func() { cancelLoops(); wg.Wait() }()
	// startLoops begins what runs beside the command. `stop` is for when Krater says that the job has ended.
	startLoops := func(stop func(why string)) {
		wg.Add(2)
		go func() {
			defer wg.Done()
			heartbeatLoop(loops, api, seconds(info.HeartbeatSeconds, 60), gpu,
				func() { stop(kraterAskedWhy) },
				func() { saveCheckpoints(loops, api, checkpoints) })
		}()
		go func() {
			defer wg.Done()
			// At once, not after a full interval: on a container restarted on the same machine (an outbid machine that
			// Vast resumed), what the last run wrote and never uploaded was kept (restoreFiles), and a host outbid more
			// often than the interval would otherwise never upload. With nothing changed, this uploads nothing.
			pushOnce(loops, checkpoints)
			syncLoop(loops, checkpoints, seconds(info.CheckpointSyncSeconds, 600))
		}()
		if logs != nil {
			wg.Add(1)
			go func() { defer wg.Done(); syncLoop(loops, logs, seconds(info.LogSyncSeconds, 60)) }()
		}
	}
	// command runs the job's command once, from its start to its end, and calls `begun` with what stops it when it
	// runs. With an error it didn't start.
	command := func(env []string, begun func(stop func(why string))) (int, error) {
		var cmd *exec.Cmd
		var drain func(limit time.Duration)
		var err error
		if cfg.Sandbox != nil {
			if code, err := stopped(); err != nil {
				return code, err
			}
			cmd, err = cfg.Sandbox.Start(info.Command, env, stdout)
			if err != nil {
				if code, err := stopped(); err != nil {
					return code, err // the stop is why it didn't start
				}
				if errors.Is(err, errJobFault) {
					logf("%v", err)
					_, _ = logs.Push(setup)
					return giveUp(err)
				}
				// Not the job's fault, and nothing ran: no exit report, so that Krater moves the job.
				return ExitUnsafe, fmt.Errorf("%w: %w", errUnsafe, err)
			}
		} else {
			cmd = startPlain(info.Command, env)
			if drain, err = pipeOutput(cmd, stdout, stderr); err != nil {
				_ = api.Exit(setup, 127, nil)
				return 127, fmt.Errorf("could not start the command: %w", err)
			}
		}
		terminate := func() { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM) }
		kill := func() { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
		if cfg.Sandbox != nil {
			terminate = func() { cfg.Sandbox.Terminate(cmd) }
			kill = func() { cfg.Sandbox.Kill(cmd) }
		}

		done := make(chan struct{})
		ended := func() bool {
			select {
			case <-done:
				return true
			default:
				return false
			}
		}
		var stopOnce sync.Once
		stop := func(why string) {
			stopOnce.Do(func() {
				if stops.hasEnded() || ended() {
					return // its process number may be another's by now
				}
				if why == smokeStopWhy {
					smokeStopped.Store(true)
				}
				if stoppedForLimit(why) {
					limitStopped.Store(true)
				}
				first := time.Now().Add(stopWait)
				end := first
				if grace := min(seconds(info.StopGraceSeconds, 0), maxStopGrace); grace > stopWait &&
					(why == kraterAskedWhy || stops.graceAsked()) {
					end = time.Now().Add(grace)
				}
				logf("%s", why)
				if end.After(first) {
					logf("the command has up to %s to save and end before it is stopped for good",
						time.Until(stops.killBy(first, end)).Round(time.Second))
				}
				api.Shell.notice("The job is being stopped, and this shell ends with it.")
				terminate()
				go func() {
					for time.Now().Before(stops.killBy(first, end)) {
						select {
						case <-done:
							return
						case <-time.After(min(time.Second, max(time.Until(stops.killBy(first, end)), 0))):
						}
					}
					if !ended() {
						kill()
					}
				}()
			})
		}
		stops.running(stop) // from here a stop from outside stops the command, not the uploads
		// Stopping itself, the machine first stops the command and gives it a moment to save a last checkpoint.
		cfg.SelfStop.Before(func() {
			stop("stopping the command: this machine is stopping itself")
			select {
			case <-done:
			case <-time.After(45 * time.Second):
			}
		})
		if info.SmokeSeconds > 0 {
			// A smoke test: the command's first minutes on the real machine are the test. The timer starts with the
			// command, after the pull and the restores, so they don't eat into it.
			logf("smoke test: the command is stopped after %d seconds if it hasn't ended by then", info.SmokeSeconds)
			go func() {
				select {
				case <-done:
				case <-time.After(time.Duration(info.SmokeSeconds) * time.Second):
					stop(smokeStopWhy)
				}
			}()
		}
		if team == nil && api.Limit != nil {
			wg.Add(1)
			go func() {
				defer wg.Done()
				api.Limit.watch(done, func() {
					try, cancel := context.WithTimeout(loops, limitAsk)
					defer cancel()
					_, _ = api.HeartbeatReply(try, map[string]any{"phase": "running"})
				}, stop)
			}()
		}
		begun(stop)

		code := exitCode(cmd.Wait())
		stops.ended()
		close(done)
		if cfg.Sandbox != nil {
			kill() // whatever the command left running, before the last look at its files
		} else {
			drain(10 * time.Second)
			if leftRunning(cmd.Process.Pid) {
				logf("the command ended but left a process running; Krater stops it now, and anything it writes later is lost")
			}
		}
		return code, nil
	}

	var code int
	if team == nil {
		if code, err = command(env, startLoops); err != nil {
			return code, err
		}
	} else {
		startLoops(func(string) { team.leave() })
		if code, err = runRounds(setup, team, stops, env, command, smokeStopped.Load); err != nil {
			if stopCode, stopErr := stopped(); stopErr != nil && !errors.Is(err, errUnsafe) {
				return stopCode, stopErr
			}
			if errors.Is(err, errNoCluster) {
				return setupFailed(whole, api, "starting with the other machines", err)
			}
			return code, err
		}
	}
	stops.ended()
	ctx = whole
	cancelLoops()
	wg.Wait()
	api.Shell.wait(20 * time.Second) // Krater hears how a session ended before it hears of the job's end
	if cfg.SelfStop.Fired() {
		// Not the job's own end: report nothing, or Krater would finish the job when it's back. The machine stops,
		// and Krater starts it again; the command then resumes from its checkpoints.
		logf("the command stopped (code %d) because this machine is stopping itself", code)
		return code, nil
	}
	interrupted := stops.interrupted()
	if interrupted && stops.request().Fault != nil {
		if why := stops.request().Fault(); why != "" {
			logf("%s", why)
			interrupted = false
		}
	}
	if interrupted && stops.request().Shared {
		if why := api.SharedFull(uploads); why != "" {
			logf("%s", why)
			interrupted = false
		}
	}
	if interrupted {
		// The machine is taken back: keep what the job saved, report no exit, and Krater starts it elsewhere.
		logf("the command stopped (code %d) because this machine is needed", code)
		for _, s := range []*Syncer{checkpoints, logs} {
			if s == nil {
				continue
			}
			if err := retry(uploads, interruptedPushWindow, func() error { _, err := s.Push(uploads); return err }); err != nil {
				logf("the last upload of %s failed: %v", s.Area, err)
			}
		}
		return ExitInterrupted, errInterrupted
	}
	if smokeStopped.Load() {
		logf("smoke test passed: the command ran its time without failing (it stopped with code %d)", code)
	} else if limitStopped.Load() {
		logf("the command stopped (code %d); saving its files", code)
	} else {
		logf("the command exited with code %d", code)
	}

	// A transient storage error here would lose the job's outputs while it shows as succeeded, so retry for a while.
	// Past the window the machine still reports the exit (it mustn't bill forever), but says loudly what is missing;
	// in the exit
	// report, and in the log, which goes last so that the line reaches it too.
	ended := time.Now()
	var lost []string
	var unsaved []Unsaved
	cut := false // the machine must be clear before everything is saved
	for _, s := range []*Syncer{checkpoints, outputs} {
		n := 0
		var err error
		whileSaving(ctx, api, beatEvery, func() {
			err = retryFinal(uploads, ended, func() error {
				pushed, err := s.Push(uploads)
				n += pushed
				return err
			})
		})
		if err != nil {
			logf("final upload of %s FAILED after retrying: %v", s.Area, err)
			lost = append(lost, s.Area)
			unsaved = append(unsaved, s.missing())
			cut = cut || (uploads.Err() != nil && errors.Is(err, context.Canceled))
		} else if n > 0 {
			logf("uploaded %d %s files", n, s.Area)
		}
	}
	if cut && code == 0 && stops.request() == nil && !limitStopped.Load() {
		// Reported as done, the job would have lost its results. Unreported, it runs again from its checkpoints. One that
		// failed, or was stopped for what it did, has ended all the same.
		logf("this machine is needed before the results are saved: the job runs again elsewhere")
		return ExitInterrupted, errInterrupted
	}
	if len(lost) > 0 {
		logf("WARNING: the %s were NOT fully saved; those files are missing from Krater",
			strings.Join(lost, " and "))
	}
	if logs != nil {
		var err error
		whileSaving(ctx, api, beatEvery, func() {
			err = retryFinal(uploads, ended, func() error { _, err := logs.Push(uploads); return err })
		})
		if err != nil {
			logf("final upload of the output log failed: %v", err)
			unsaved = append(unsaved, Unsaved{Area: logs.Area})
		}
	} else {
		unsaved = append(unsaved, Unsaved{Area: "logs"}) // it couldn't be kept at all
	}
	cfg.Metrics.Final(ctx, api) // before the exit report, after which Krater refuses the token
	report := func() error { return api.Exit(ctx, code, unsaved) }
	if smokeStopped.Load() {
		report = func() error { return api.ExitSmokeStopped(ctx, code, unsaved) }
	} else if limitStopped.Load() {
		report = func() error { return api.ExitLimitStopped(ctx, code, len(lost) == 0, unsaved) }
	}
	if err := retry(ctx, 10*time.Minute, report); err != nil {
		return code, fmt.Errorf("could not report the exit code: %w", err)
	}
	return code, nil
}

// boxLog sends the runner's own log lines to a file uploaded as the box's log (`logs/attempt-<n>.log`). It returns the
// log's syncer and a function that puts the log back as it was, or nil when the file can't be made.
func boxLog(cfg Config, info *StartInfo, api *API, storageHTTP *http.Client) (*Syncer, func()) {
	logDir := cfg.LogDir
	if logDir == "" {
		logDir = filepath.Join(fallbackBases()[0], "krater-logs")
	}
	out, err := newLogFile(logDir, info.Attempt, LogMaxBytes)
	if err != nil {
		logf("can't save the runner's log for Krater: %v", err)
		return nil, nil
	}
	previous := log.Writer()
	log.SetOutput(io.MultiWriter(previous, out))
	logf("box %s, attempt %d (runner %s): this log has the runner's own lines, not what you run", info.JobID,
		info.Attempt, version)
	return NewSyncer(api, "logs", logDir, storageHTTP), func() {
		log.SetOutput(previous)
		out.Close()
	}
}

// limitAsk is how long the runner waits for Krater's last word on a limit before it stops the command.
const limitAsk = 10 * time.Second

// interruptedPushWindow bounds the retries of the last uploads on a machine that is taken back.
var interruptedPushWindow = 2 * time.Minute

// uploadMargin is the time before a machine must be clear at which the last uploads are cut off, and killMargin the
// time before that at which a command that is still there is killed. Variables so that tests can shorten them.
var (
	uploadMargin = 20 * time.Second
	killMargin   = 10 * time.Second
	// stopWait is how long a command that was asked to end has before it is killed...
	stopWait = 30 * time.Second
	// ...unless Krater gave the job a longer grace (StartInfo.StopGraceSeconds) and asked to stop it, or the agent
	// did with no machine deadline sooner (StopRequest.Grace). Then the last uploads keep uploadReserve before the
	// machine must be clear: the agent's stopLead holds the grace, these and some room.
	uploadReserve = 90 * time.Second
)

// maxStopGrace is the most a job's grace may be, whatever Krater says.
const maxStopGrace = 10 * time.Minute

// kraterAskedWhy is why a job stops that Krater ended: its team cancelled it, or it reached a limit.
const kraterAskedWhy = "Krater asked to stop the job"

// stopWatch turns stop requests into the end of the setup or, once the command runs, into a stop of the command. A
// request after the command ended changes nothing of the job's outcome, only how long its uploads may take.
type stopWatch struct {
	mu            sync.Mutex
	req           *StopRequest // came before the command ended; one that takes the machine back wins
	by            time.Time    // the earliest of all requests, or zero
	cutoff        *time.Timer
	stop          func(why string)
	over          bool
	quit          chan struct{}
	cancelSetup   func()
	cancelUploads func()
}

func watchStops(requests <-chan StopRequest, cancelSetup, cancelUploads func()) *stopWatch {
	w := &stopWatch{quit: make(chan struct{}), cancelSetup: cancelSetup, cancelUploads: cancelUploads}
	go func() {
		for {
			select {
			case <-w.quit:
				return
			case req := <-requests:
				w.take(req)
			}
		}
	}()
	return w
}

func (w *stopWatch) take(req StopRequest) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if !req.By.IsZero() && (w.by.IsZero() || req.By.Before(w.by)) {
		w.by = req.By
		if w.cutoff != nil {
			w.cutoff.Stop()
		}
		w.cutoff = time.AfterFunc(time.Until(req.By.Add(-uploadMargin)), w.cancelUploads)
	}
	if w.over || (w.req != nil && (w.req.Interrupted || !req.Interrupted)) {
		return
	}
	w.req = &req
	if w.stop == nil {
		w.cancelSetup()
	} else {
		go w.stop(req.Why)
	}
}

// killBy is when a command that was asked to end is killed: at `end`, or sooner when the machine must be clear.
// `first` is when it would be without a grace (stopWait after the stop): a grace past it ends where the last uploads
// still have uploadReserve, but never before `first`.
func (w *stopWatch) killBy(first, end time.Time) time.Time {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.by.IsZero() {
		return end
	}
	if keep := w.by.Add(-uploadReserve); end.After(first) && keep.Before(end) {
		end = first
		if keep.After(first) {
			end = keep
		}
	}
	if at := w.by.Add(-uploadMargin - killMargin); at.Before(end) {
		return at
	}
	return end
}

// graceAsked says whether the request that stops the job lets it have its grace.
func (w *stopWatch) graceAsked() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.req != nil && w.req.Grace
}

// running says how to stop the command now that it runs, and stops it if a request came just before.
func (w *stopWatch) running(stop func(why string)) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.stop = stop
	if w.req != nil {
		go stop(w.req.Why)
	}
}

func (w *stopWatch) ended() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.over = true
}

// again is for a command that isn't the last: a request now ends the wait for the next one.
func (w *stopWatch) again() {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.stop, w.over = nil, false
	if w.req != nil {
		w.cancelSetup()
	}
}

func (w *stopWatch) hasEnded() bool {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.over
}

func (w *stopWatch) request() *StopRequest {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.req
}

// interrupted says the job goes on elsewhere: the machine is taken back.
func (w *stopWatch) interrupted() bool {
	req := w.request()
	return req != nil && req.Interrupted
}

func (w *stopWatch) close() { close(w.quit) }

// smokeStopWhy is the runner's log line when a smoke test's timer stops the command (and how `stop` knows it was).
const smokeStopWhy = "smoke test: the command ran its time without failing; stopping it"

// finalPushWindow bounds the retries of the final upload after the command exits.
var finalPushWindow = 5 * time.Minute

// finalPushPatience is finalPushWindow while storage or Krater can't be reached at all. A partner site's network lost new
// connections for up to 25 minutes at a time (2026-12-27): a job that ended then would have shown as succeeded without
// its last files.
var finalPushPatience = time.Hour

// retryFinal retries an upload after the command, which ended at `ended`.
func retryFinal(ctx context.Context, ended time.Time, push func() error) error {
	return retryUntil(ctx, func(err error) time.Time {
		if passing(err) {
			return ended.Add(max(finalPushPatience, finalPushWindow))
		}
		return ended.Add(finalPushWindow)
	}, 32*time.Second, push)
}

// saveCheckpoints uploads the checkpoints now and confirms it: Krater asks before stopping all compute (a regular
// stop), then destroys the machine. Confirm only a save that happened; on failure Krater keeps asking until its
// deadline, and then stops the machine anyway.
func saveCheckpoints(ctx context.Context, api *API, checkpoints *Syncer) {
	err := retry(ctx, boxSaveWindow, func() error {
		_, err := checkpoints.Push(ctx)
		return err
	})
	if err != nil {
		logf("saving the checkpoints failed, NOT confirming the save to Krater: %v", err)
		return
	}
	if err := api.Synced(ctx); err != nil {
		logf("could not confirm the save: %v", err)
		return
	}
	logf("saved the checkpoints; Krater is stopping this machine")
}

// heartbeatLoop reports the machine's state every `every`. `stop` runs when Krater says the job has ended, and `save`
// when it asks for the checkpoints before stopping the machine; either may be nil.
func heartbeatLoop(ctx context.Context, api *API, every time.Duration, gpu func() (float64, bool), stop, save func()) {
	sampler := newGPUSampler(gpu)
	sampler.take() // so the first heartbeat already carries a sample
	go sampler.run(ctx, 15*time.Second)
	now, ticker := every, time.NewTicker(every)
	defer ticker.Stop()
	for {
		beat := map[string]any{"phase": "running"}
		if util, ok := sampler.average(); ok {
			beat["gpu_util"] = util
		}
		addNetUse(beat)
		addArriving(beat)
		reply, err := api.HeartbeatReply(ctx, beat)
		shouldStop := err == nil && reply.Stop
		var denied *ErrDenied
		switch {
		case errors.As(err, &denied):
			shouldStop = true
		case err != nil && ctx.Err() == nil:
			logf("heartbeat failed: %v", err)
		}
		if err == nil && reply.Sync && !shouldStop && save != nil {
			save()
		}
		if shouldStop {
			if stop != nil {
				stop()
			} else {
				return
			}
		}
		if next := api.Shell.beatEvery(every); next != now {
			ticker.Reset(next)
			now = next
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func syncLoop(ctx context.Context, s *Syncer, every time.Duration) {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			for passing(pushOnce(ctx, s)) {
				select {
				case <-ctx.Done():
					return
				case <-time.After(min(syncAgain, every)):
				}
			}
		}
	}
}

// syncAgain is the pause after a push that failed for a reason that passes: a checkpoint mustn't wait for the whole next
// interval then.
var syncAgain = time.Minute

func pushOnce(ctx context.Context, s *Syncer) error {
	n, err := s.PushTimed(ctx)
	switch {
	case s.Area == "logs" && errors.As(err, new(*noConnection)): // the line's own words are enough
	case err != nil && ctx.Err() == nil:
		logf("%s upload failed: %v", s.Area, err)
	case n > 0 && s.Area != "logs": // a line about the log would change the log, and upload it again
		logf("uploaded %d %s files", n, s.Area)
	}
	return err
}

func exitCode(err error) int {
	if err == nil {
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		if status, ok := exitErr.Sys().(syscall.WaitStatus); ok && status.Signaled() {
			return 128 + int(status.Signal())
		}
		return exitErr.ExitCode()
	}
	return -1
}

func boolEnv(b bool) string {
	if b {
		return "1"
	}
	return "0"
}

func seconds(n, fallback int) time.Duration {
	if n <= 0 {
		n = fallback
	}
	return time.Duration(n) * time.Second
}

// restoreInputs copies the project inputs the job asked for into cfg.InputDir. On failure it tells Krater the job
// couldn't start and returns SetupFailed.
//
// Large ones are left for later, added to `large`, where the machine keeps them or a cluster's machines share them out.
func restoreInputs(ctx context.Context, api *API, cfg *Config, info *StartInfo, storage *http.Client, fallbacks []string,
	large []*jobFiles) ([]*jobFiles, int, error) {
	dir, err := usableDir(cfg.InputDir, fallbacks...)
	if err == nil {
		cfg.InputDir = dir
		var n int
		inputs := NewSyncer(api, "inputs", cfg.InputDir, storage)
		inputs.Files = cfg.Files
		machines := 1
		if info.Cluster != nil && info.Cluster.Fetches {
			machines = info.Cluster.Machines
		}
		if cfg.Keep != nil || machines > 1 {
			inputs.Large = func(f RemoteFile) bool { return f.Size >= largeInput && sha256Hex.MatchString(f.Version) }
		}
		n, err = restoreFully(ctx, inputs, inputRestoreWindow)
		if err == nil {
			logf("copied %d input files into %s", n, cfg.InputDir)
			if len(inputs.large) > 0 {
				large = append(large, largeInputs(inputs, cfg.Keep, machines))
			}
			return large, 0, nil
		}
	}
	code, err := setupFailed(ctx, api, "copying the job's inputs", err)
	return nil, code, err
}

// hasEnv says whether `env` (NAME=value entries) sets `name`.
func hasEnv(env []string, name string) bool {
	for _, entry := range env {
		if strings.HasPrefix(entry, name+"=") {
			return true
		}
	}
	return false
}
