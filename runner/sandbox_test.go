package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// plainSandbox is a Sandbox without protections, to test what the runner does around one.
type plainSandbox struct {
	refuse error
	env    []string
	drain  func(time.Duration)
}

func (s *plainSandbox) Start(command string, env []string, out io.Writer) (*exec.Cmd, error) {
	if s.refuse != nil {
		return nil, s.refuse
	}
	s.env = env
	cmd := startPlain(command, append(env, "PATH=/usr/bin:/bin"))
	drain, err := pipeOutput(cmd, out, out)
	s.drain = drain
	return cmd, err
}

func (s *plainSandbox) Path(host string) string { return "/krater/" + filepath.Base(host) }
func (s *plainSandbox) Terminate(cmd *exec.Cmd) { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM) }
func (s *plainSandbox) Kill(cmd *exec.Cmd) {
	_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
	s.drain(time.Second)
}

// onHost is a job's configuration as the machine's agent makes it.
func onHost(t *testing.T, f *fakeKrater, s Sandbox, stops chan StopRequest) Config {
	t.Helper()
	cfg := f.cfg(t)
	jail, err := newJailTree(t.TempDir())
	must(t, err)
	t.Cleanup(func() { jail.Close() })
	cfg.CheckpointDir, cfg.OutputDir = filepath.Join(jail.base, "checkpoints"), filepath.Join(jail.base, "outputs")
	cfg.InputDir, cfg.LogDir = filepath.Join(jail.base, "inputs"), t.TempDir()
	cfg.Files, cfg.Sandbox, cfg.Stops = jail, s, stops
	journal := log.Writer()
	t.Cleanup(func() { log.SetOutput(journal) })
	return cfg
}

func runSandboxed(t *testing.T, f *fakeKrater, s Sandbox, stops chan StopRequest) (int, error) {
	t.Helper()
	cfg := onHost(t, f, s, stops)
	return Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
}

func TestASandboxedCommandGetsNothingOfTheRunnersEnvironment(t *testing.T) {
	t.Setenv("KRATER_JOB_TOKEN", "tok")
	t.Setenv("SOMETHING_OF_THE_HOST", "x")
	f := newFakeKrater(t)
	f.command = "echo hello; echo $KRATER_CHECKPOINT_DIR"
	f.secrets = map[string]string{"HF_TOKEN": "s"}
	s := &plainSandbox{}
	if code, err := runSandboxed(t, f, s, nil); code != 0 || err != nil {
		t.Fatalf("Run = %d, %v", code, err)
	}
	env := strings.Join(s.env, "\n")
	for _, private := range []string{"KRATER_JOB_TOKEN", "KRATER_RUNNER_URL", "SOMETHING_OF_THE_HOST", "PATH="} {
		if strings.Contains(env, private) {
			t.Errorf("the command's environment has %s", private)
		}
	}
	if !strings.Contains(env, "HF_TOKEN=s") || !strings.Contains(env, "KRATER_OUTPUT_DIR=/krater/outputs") {
		t.Errorf("the environment lacks what the job needs:\n%s", env)
	}
	if log := string(f.object("logs/attempt-1.log")); !strings.Contains(log, "hello\n/krater/checkpoints\n") {
		t.Errorf("log:\n%s", log)
	}
}

func TestAnUnsafeSandboxReportsNoExitOfTheJob(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "true"
	code, err := runSandboxed(t, f, &plainSandbox{refuse: errors.New("no filter")}, nil)
	if code != ExitUnsafe || !errors.Is(err, errUnsafe) || len(f.exitCodes) != 0 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestAStoppedJobSavesAndReportsNoExitWhenItGoesOnElsewhere(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `trap 'echo saved > "` + "$DIR" + `/x"; exit 0' TERM; while :; do sleep 0.1; done`
	stops := make(chan StopRequest, 1)
	time.AfterFunc(700*time.Millisecond, func() { stops <- StopRequest{Why: "needed", Interrupted: true} })
	cfg := onHost(t, f, &plainSandbox{}, stops)
	f.command = strings.ReplaceAll(f.command, "$DIR", cfg.CheckpointDir)
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if code != ExitInterrupted || !errors.Is(err, errInterrupted) || len(f.exitCodes) != 0 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
	if string(f.object("checkpoints/x")) != "saved\n" {
		t.Errorf("the checkpoint isn't saved: %v", keys(f.objects))
	}
}

func TestAStopThatIsTheJobsOwnFaultReportsItsExit(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "exec sleep 30"
	stops := make(chan StopRequest, 1)
	time.AfterFunc(700*time.Millisecond, func() { stops <- StopRequest{Why: "too much disk"} })
	if code, err := runSandboxed(t, f, &plainSandbox{}, stops); code != 143 || err != nil {
		t.Errorf("Run = %d, %v", code, err)
	}
	if len(f.exitCodes) != 1 || f.exitCodes[0] != 143 {
		t.Errorf("Krater got %v", f.exitCodes)
	}
}

func TestAStopBeforeTheCommandRunsNothing(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "echo ran"
	f.server.Close() // Krater is away, so the runner is still asking to start
	stops := make(chan StopRequest, 1)
	stops <- StopRequest{Why: "needed", Interrupted: true}
	s := &plainSandbox{}
	if code, err := runSandboxed(t, f, s, stops); code != ExitInterrupted || !errors.Is(err, errInterrupted) || s.env != nil {
		t.Errorf("Run = %d, %v; started with %v", code, err, s.env)
	}
}

func TestTheRunnersLinesNameNoAddressAndNoSignedURL(t *testing.T) {
	for line, want := range map[string]string{
		"dial tcp 10.1.2.3:443: refused":                           "dial tcp <address>: refused",
		"dial tcp [2600:1:2::9]:443: x":                            "dial tcp <address>: x",
		`Put "https://s.example/a/b?X-Amz-Signature=abc&x=1": EOF`: `Put "https://s.example/a/b?...": EOF`,
		"2026/12/21 17:34:40 krater-runner: uploaded 3 files":      "2026/12/21 17:34:40 krater-runner: uploaded 3 files",
		"dial tcp [2600::1]:443: x":                                "dial tcp <address>: x",
		"dial tcp [fe80::1%eth0]:443: x":                           "dial tcp <address>: x",
		"read udp [::1]:53":                                        "read udp <address>",
		"no route to fd00::2: x":                                   "no route to <address>: x",
		"tcp:fe80::1.":                                             "tcp:<address>.",
		"[::ffff:10.0.0.1]:80":                                     "<address>",
		"std::vector exit code: 1":                                 "std::vector exit code: 1",
	} {
		if got := scrub(line); got != want {
			t.Errorf("scrub(%q) = %q, want %q", line, got, want)
		}
	}
}

// restoreHook runs `on` at the first download from storage and then waits until that request is given up.
type restoreHook struct{ on func() }

func (h restoreHook) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Method == http.MethodGet {
		h.on()
		<-r.Context().Done()
	}
	return http.DefaultTransport.RoundTrip(r)
}

func TestAStopDuringARestoreStartsNothingAndKeepsTheCheckpoints(t *testing.T) {
	for _, interrupted := range []bool{true, false} {
		f := newFakeKrater(t)
		f.objects["checkpoints/latest.pt"] = []byte("step 90000")
		stops := make(chan StopRequest, 1)
		s := &plainSandbox{}
		cfg := onHost(t, f, s, stops)
		f.command = `echo "step 0" > ` + cfg.CheckpointDir + `/latest.pt; sleep 1`
		storage := &http.Client{Transport: restoreHook{func() { stops <- StopRequest{Why: "too much disk", Interrupted: interrupted} }}}
		code, err := Run(context.Background(), cfg, http.DefaultClient, storage, noGPU)
		if s.env != nil || err == nil || string(f.object("checkpoints/latest.pt")) != "step 90000" {
			t.Errorf("Run = %d, %v; started %v; stored %q", code, err, s.env != nil, f.object("checkpoints/latest.pt"))
		}
		if want := map[bool]int{true: ExitInterrupted, false: SetupFailed}[interrupted]; code != want {
			t.Errorf("code %d, want %d", code, want)
		}
		// The job's own fault ends it; otherwise it goes on elsewhere.
		if ended := len(f.exitCodes) == 1; ended == interrupted {
			t.Errorf("Krater got %v", f.exitCodes)
		}
	}
}

func TestAnImageThatCannotRunEndsItsJob(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "true"
	code, err := runSandboxed(t, f, &plainSandbox{refuse: errJobFault}, nil)
	if code != SetupFailed || !errors.Is(err, errTold) || len(f.exitCodes) != 1 || f.exitCodes[0] != SetupFailed {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestACommandThatLeavesAProcessBehindStillEnds(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "sleep 60 & exit 0"
	start := time.Now()
	code, err := runSandboxed(t, f, &plainSandbox{}, nil)
	if code != 0 || err != nil || len(f.exitCodes) != 1 || f.exitCodes[0] != 0 || time.Since(start) > 5*time.Second {
		t.Errorf("Run = %d, %v after %s; Krater got %v", code, err, time.Since(start), f.exitCodes)
	}
}

// lateSandbox gets a stop just after its command ended.
type lateSandbox struct {
	plainSandbox
	stops      chan StopRequest
	by         time.Time
	terminated bool
}

func (s *lateSandbox) Terminate(*exec.Cmd) { s.terminated = true }
func (s *lateSandbox) Kill(*exec.Cmd) {
	s.stops <- StopRequest{Why: "needed", Interrupted: true, By: s.by}
	time.Sleep(50 * time.Millisecond)
	s.drain(time.Second)
}

func TestAStopAfterTheCommandEndedKeepsItsResult(t *testing.T) {
	f := newFakeKrater(t)
	stops := make(chan StopRequest, 1)
	s := &lateSandbox{stops: stops, by: time.Now().Add(time.Hour)}
	cfg := onHost(t, f, s, stops)
	f.command = "echo result > " + cfg.OutputDir + "/r"
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if code != 0 || err != nil || len(f.exitCodes) != 1 || string(f.object("outputs/r")) != "result\n" || s.terminated {
		t.Errorf("Run = %d, %v; Krater got %v and %v; terminated %v", code, err, f.exitCodes, keys(f.objects), s.terminated)
	}
}

// endedAtTheCutoff runs a job whose machine must be clear at the moment its command has ended.
func endedAtTheCutoff(t *testing.T, command string) (int, error, *fakeKrater) {
	f := newFakeKrater(t)
	stops := make(chan StopRequest, 1)
	cfg := onHost(t, f, &lateSandbox{stops: stops, by: time.Now()}, stops)
	f.command = strings.ReplaceAll(command, "$OUT", cfg.OutputDir)
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	return code, err, f
}

func TestResultsThatCannotBeSavedInTimeAreNotReportedAsDone(t *testing.T) {
	code, err, f := endedAtTheCutoff(t, "echo result > $OUT/r")
	if code != ExitInterrupted || !errors.Is(err, errInterrupted) || len(f.exitCodes) != 0 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestAJobWithNothingLeftToSaveEndsAtTheCutoff(t *testing.T) {
	if code, err, f := endedAtTheCutoff(t, "true"); code != 0 || err != nil || len(f.exitCodes) != 1 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestAFailedJobIsReportedAlsoWhenItsFilesAreCutOff(t *testing.T) {
	code, err, f := endedAtTheCutoff(t, "echo result > $OUT/r; exit 9")
	if code != 9 || err != nil || len(f.exitCodes) != 1 || f.exitCodes[0] != 9 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestAJobStoppedForWhatItDidNeverMovesOn(t *testing.T) {
	upload, kill := uploadMargin, killMargin
	defer func() { uploadMargin, killMargin = upload, kill }()
	uploadMargin, killMargin = time.Second, time.Second
	f := newFakeKrater(t)
	f.putDelay = 5 * time.Second // longer than the machine has
	stops := make(chan StopRequest, 1)
	cfg := onHost(t, f, &plainSandbox{}, stops)
	f.command = `trap 'echo big > ` + cfg.OutputDir + `/r; exit 0' TERM; while :; do sleep 0.1; done`
	time.AfterFunc(700*time.Millisecond, func() { stops <- StopRequest{Why: "too much disk", By: time.Now().Add(4 * time.Second)} })
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if code != 0 || errors.Is(err, errInterrupted) || len(f.exitCodes) != 1 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
	}
}

func TestALaterStopThatTakesTheMachineBackCounts(t *testing.T) {
	cancelled := make(chan struct{})
	requests := make(chan StopRequest, 1)
	w := watchStops(requests, func() {}, func() { close(cancelled) })
	defer w.close()
	requests <- StopRequest{Why: "drain", By: time.Now().Add(time.Hour)}
	requests <- StopRequest{Why: "needed", Interrupted: true, By: time.Now()}
	select {
	case <-cancelled:
	case <-time.After(5 * time.Second):
		t.Fatal("the uploads go on past the time the machine must be clear")
	}
	if !w.interrupted() {
		t.Error("the machine is taken back, but the job isn't interrupted")
	}
	requests <- StopRequest{Why: "too much disk"}
	time.Sleep(50 * time.Millisecond)
	if !w.interrupted() {
		t.Error("a later request undid it")
	}
}

func TestAStopWhileABackgroundProcessRunsKeepsTheResult(t *testing.T) {
	f := newFakeKrater(t)
	stops := make(chan StopRequest, 1)
	cfg := onHost(t, f, &plainSandbox{}, stops)
	f.command = "echo result > " + cfg.OutputDir + "/r; sleep 60 & sleep 0.2; exit 0"
	time.AfterFunc(2*time.Second, func() { stops <- StopRequest{Why: "needed", Interrupted: true} })
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if code != 0 || err != nil || len(f.exitCodes) != 1 || string(f.object("outputs/r")) != "result\n" {
		t.Errorf("Run = %d, %v; Krater got %v and %v", code, err, f.exitCodes, keys(f.objects))
	}
}

func TestACommandThatIgnoresTheStopIsKilledInTime(t *testing.T) {
	f := newFakeKrater(t)
	stops := make(chan StopRequest, 1)
	cfg := onHost(t, f, &plainSandbox{}, stops)
	f.command = `trap "" TERM; while :; do sleep 0.1; done`
	start := time.Now()
	time.AfterFunc(700*time.Millisecond, func() {
		stops <- StopRequest{Why: "needed", Interrupted: true, By: time.Now().Add(uploadMargin + killMargin + 2*time.Second)}
	})
	code, _ := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if took := time.Since(start); code != ExitInterrupted || took > 10*time.Second || took < 2*time.Second {
		t.Errorf("Run = %d after %s", code, took)
	}
}

func TestAnErrorOfAJobNamesNoSignedURL(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "true"
	cause := errors.New(`Get "https://s/x?sig=1": dial tcp 10.1.2.3:443: refused` + "\nFORGED")
	_, err := runSandboxed(t, f, &plainSandbox{refuse: cause}, nil)
	if text := err.Error(); strings.Contains(text, "sig=1") || strings.Contains(text, "10.1.2.3") || strings.Contains(text, "\n") {
		t.Errorf("the error says %q", text)
	}
	if !errors.Is(err, cause) || !errors.Is(err, errUnsafe) {
		t.Error("the error lost its cause")
	}
}

type deadStorage struct{}

func (deadStorage) RoundTrip(*http.Request) (*http.Response, error) {
	return nil, errors.New("dial tcp: lookup storage.example on 46.7.0.53:53: no such host")
}

func TestAFailedRestoreTellsTheTeamNoAddressOfTheMachine(t *testing.T) {
	shortWindows(t, 50*time.Millisecond)
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/latest.pt"] = []byte("step 900")
	code, _ := Run(context.Background(), onHost(t, f, &plainSandbox{}, nil), http.DefaultClient, &http.Client{Transport: deadStorage{}}, noGPU)
	if code != SetupFailed || len(f.setupErrors) != 1 || !strings.Contains(f.setupErrors[0], "no such host") ||
		strings.Contains(f.setupErrors[0], "46.7.0.53") {
		t.Errorf("Run = %d; Krater was told %q", code, f.setupErrors)
	}
}

func TestAJobThatCannotRunIsReportedAgainWhenKraterIsAway(t *testing.T) {
	previous := retryFirstWait
	retryFirstWait = time.Millisecond
	defer func() { retryFirstWait = previous }()
	f := newFakeKrater(t)
	f.command = "true"
	failures := 2
	api := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if strings.HasSuffix(r.URL.Path, "/exit") && failures > 0 {
			failures--
			return nil, errors.New("no route")
		}
		return http.DefaultTransport.RoundTrip(r)
	})}
	cfg := onHost(t, f, &plainSandbox{refuse: errJobFault}, nil)
	if _, err := Run(context.Background(), cfg, api, http.DefaultClient, noGPU); err == nil || len(f.exitCodes) != 1 {
		t.Errorf("%v; Krater got %v", err, f.exitCodes)
	}
}

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestASandboxedJobUsesNoFolderOutsideItsOwn(t *testing.T) {
	f := newFakeKrater(t)
	f.command = "true"
	cfg := onHost(t, f, &plainSandbox{}, nil)
	cfg.LogDir = ""
	if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != SetupFailed || err == nil {
		t.Errorf("without a log folder: %d, %v", code, err)
	}
	previous := mkdirAll
	defer func() { mkdirAll = previous }()
	var made []string
	mkdirAll = func(path string, _ fs.FileMode) error { made = append(made, path); return fs.ErrPermission }
	cfg = onHost(t, f, &plainSandbox{}, nil)
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	if code != SetupFailed || err == nil || len(made) != 1 || made[0] != cfg.CheckpointDir {
		t.Errorf("Run = %d, %v; tried %v", code, err, made)
	}
}

func TestTheMachinesJournalGetsScrubbedLines(t *testing.T) {
	var out bytes.Buffer
	previous := log.Writer()
	log.SetOutput(&out)
	defer log.SetOutput(previous)
	f := newFakeKrater(t)
	f.command = "true"
	cfg := onHost(t, f, &plainSandbox{}, nil)
	cfg.OnStart = func(*StartInfo) { logf("Get %s via 10.1.2.3\nFORGED", "https://s/x?sig=1") } // before the job's log opens
	_, _ = Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	logf("after the job: 10.1.2.3")
	if text := out.String(); strings.Contains(text, "sig=1") || strings.Contains(text, "10.1.2.3") || strings.Contains(text, "\nFORGED") {
		t.Errorf("the journal has:\n%s", text)
	}
}

func TestARentedContainersCommandThatLeavesAProcessBehindEndsWell(t *testing.T) {
	for command, left := range map[string]bool{
		"sleep 60 & exit 0": true, "sleep 60 >/dev/null 2>&1 & exit 0": true, "sleep 0.5 & exit 0": false, "exit 0": false,
	} {
		t.Run(command, func(t *testing.T) {
			f := newFakeKrater(t)
			f.command = command
			code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)
			if code != 0 || err != nil || len(f.exitCodes) != 1 || f.exitCodes[0] != 0 {
				t.Errorf("Run = %d, %v; Krater got %v", code, err, f.exitCodes)
			}
			if said := strings.Contains(string(f.object("logs/attempt-1.log")), "left a process running"); said != left {
				t.Errorf("the log says so: %v, want %v", said, left)
			}
		})
	}
}
