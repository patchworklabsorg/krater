package main

import (
	"context"
	"errors"
	"io"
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
}

func (s *plainSandbox) Start(command string, env []string, out io.Writer) (*exec.Cmd, error) {
	if s.refuse != nil {
		return nil, s.refuse
	}
	s.env = env
	cmd := startPlain(command, append(env, "PATH=/usr/bin:/bin"), out, out)
	return cmd, cmd.Start()
}

func (s *plainSandbox) Path(host string) string { return "/krater/" + filepath.Base(host) }
func (s *plainSandbox) Terminate(cmd *exec.Cmd) { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGTERM) }
func (s *plainSandbox) Kill(cmd *exec.Cmd)      { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }

func runSandboxed(t *testing.T, f *fakeKrater, s *plainSandbox, stops chan StopRequest) (int, error) {
	t.Helper()
	cfg := f.cfg(t)
	cfg.Sandbox, cfg.Stops = s, stops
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
	cfg := f.cfg(t)
	f.command = strings.ReplaceAll(f.command, "$DIR", cfg.CheckpointDir)
	cfg.Sandbox, cfg.Stops = &plainSandbox{}, stops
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
	} {
		if got := scrub(line); got != want {
			t.Errorf("scrub(%q) = %q, want %q", line, got, want)
		}
	}
}
