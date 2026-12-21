package main

import (
	"context"
	"encoding/json"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// What /start says about the end of the job (`lifecycle`), the token file, the scratch-dir fallback and the flag_file
// self-stop (docs/compute/runner.md).

// runFinishing runs a job through runAndFinish and reports its code and whether it reached the wait.
func runFinishing(t *testing.T, f *fakeKrater, cfg Config) (int, bool) {
	t.Helper()
	waited := false
	code := runAndFinish(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU,
		func() { waited = true })
	return code, waited
}

func TestOnExitExitReturnsTheJobsCodeAfterTheFinalUploadAndNeverWaits(t *testing.T) {
	f := newFakeKrater(t)
	f.lifecycle = map[string]any{"on_exit": "exit"}
	f.command = `echo done > "$KRATER_OUTPUT_DIR/result.txt"; exit 7`

	code, waited := runFinishing(t, f, f.cfg(t))

	if code != 7 || waited {
		t.Fatalf("runAndFinish = %d, waited=%v; want 7 without waiting", code, waited)
	}
	if string(f.objects["outputs/result.txt"]) != "done\n" || len(f.exitCodes) != 1 || f.exitCodes[0] != 7 {
		t.Errorf("outputs %v, exit codes %v", keys(f.objects), f.exitCodes)
	}
}

func TestWithoutALifecycleTheRunnerWaitsAsBefore(t *testing.T) {
	f := newFakeKrater(t) // an older Krater: no lifecycle in /start
	f.command = "exit 0"

	if _, waited := runFinishing(t, f, f.cfg(t)); !waited {
		t.Error("returned without waiting for Krater to destroy the machine")
	}
	f.lifecycle = map[string]any{"on_exit": "wait"}
	if _, waited := runFinishing(t, f, f.cfg(t)); !waited {
		t.Error(`"wait" returned without waiting`)
	}
}

func TestAnUnknownOnExitWaits(t *testing.T) {
	f := newFakeKrater(t)
	f.lifecycle = map[string]any{"on_exit": "vanish"}
	f.command = "exit 0"

	if _, waited := runFinishing(t, f, f.cfg(t)); !waited {
		t.Error("an on_exit this runner doesn't know must wait, the safe default")
	}
}

func TestOnExitExitTurnsTheSelfStopSwitchOff(t *testing.T) {
	vast := newFakeVast(t)
	now := time.Now()
	s := testSelfStop(vast, &now, map[string]string{"CONTAINER_API_KEY": "k"})
	s.Configure(&StartInfo{SelfStopAfterSeconds: 3600, Lifecycle: &Lifecycle{OnExit: "exit"}})

	now = now.Add(48 * time.Hour)
	s.Check(context.Background())

	if s.Fired() || len(vast.calls()) != 0 {
		t.Errorf("fired=%v, Vast got %v", s.Fired(), vast.calls())
	}
}

func TestAnOldRunnerIgnoresTheNewStartFields(t *testing.T) {
	// What a runner from before this release decodes: unknown fields are dropped, and the rest reads as before.
	var old struct {
		JobID          string `json:"job_id"`
		VastInstanceID int64  `json:"vast_instance_id"`
	}
	body := `{"job_id": "j1", "lifecycle": {"on_exit": "exit"},
		"self_stop": {"method": "flag_file", "path": "/krater/selfstop/stop"}}`
	if err := json.Unmarshal([]byte(body), &old); err != nil || old.JobID != "j1" || old.VastInstanceID != 0 {
		t.Errorf("decoded %+v, %v", old, err)
	}
}

func TestTheTokenFileWinsOverTheVariable(t *testing.T) {
	path := filepath.Join(t.TempDir(), "token")
	os.WriteFile(path, []byte("from-file\n"), 0o600)
	t.Setenv("KRATER_RUNNER_URL", "https://krater.example")
	t.Setenv("KRATER_JOB_TOKEN", "from-env")
	t.Setenv("KRATER_JOB_TOKEN_FILE", path)

	cfg, err := configFromEnv()

	if err != nil || cfg.Token != "from-file" {
		t.Errorf("token %q, %v", cfg.Token, err)
	}
}

func TestTheVariableIsUsedWithoutATokenFile(t *testing.T) {
	t.Setenv("KRATER_RUNNER_URL", "https://krater.example")
	t.Setenv("KRATER_JOB_TOKEN", "from-env")
	t.Setenv("KRATER_JOB_TOKEN_FILE", "")

	if cfg, err := configFromEnv(); err != nil || cfg.Token != "from-env" {
		t.Errorf("token %q, %v", cfg.Token, err)
	}
}

func TestAMissingTokenFileFailsClearly(t *testing.T) {
	t.Setenv("KRATER_RUNNER_URL", "https://krater.example")
	t.Setenv("KRATER_JOB_TOKEN", "from-env") // not a fallback: the provider meant the file
	t.Setenv("KRATER_JOB_TOKEN_FILE", filepath.Join(t.TempDir(), "missing"))

	_, err := configFromEnv()

	if err == nil || !strings.Contains(err.Error(), "KRATER_JOB_TOKEN_FILE") {
		t.Errorf("err = %v", err)
	}
	empty := filepath.Join(t.TempDir(), "empty")
	os.WriteFile(empty, []byte("  \n"), 0o600)
	t.Setenv("KRATER_JOB_TOKEN_FILE", empty)
	if _, err := configFromEnv(); err == nil || !strings.Contains(err.Error(), "is empty") {
		t.Errorf("empty file: err = %v", err)
	}
}

// refusing makes mkdirAll refuse every path under `locked`, as /krater is refused to a non-root user (root can make
// anything, so the tests can't rely on file modes).
func refusing(t *testing.T, locked string) {
	t.Helper()
	real := mkdirAll
	mkdirAll = func(path string, perm os.FileMode) error {
		if strings.HasPrefix(path, locked) {
			return &fs.PathError{Op: "mkdir", Path: path, Err: fs.ErrPermission}
		}
		return real(path, perm)
	}
	t.Cleanup(func() { mkdirAll = real })
}

func TestTheStateDirFallsBackToHTCondorsScratchBeforeTmp(t *testing.T) {
	locked := filepath.Join(t.TempDir(), "krater")
	refusing(t, locked)
	scratch := t.TempDir()
	t.Setenv("KRATER_STATE_DIR", filepath.Join(locked, "state"))
	t.Setenv("_CONDOR_SCRATCH_DIR", scratch)

	dir, err := stateDir()

	if err != nil || dir != filepath.Join(scratch, "krater", "state") {
		t.Fatalf("stateDir = %q, %v", dir, err)
	}
	t.Setenv("_CONDOR_SCRATCH_DIR", "")
	if dir, err := stateDir(); err != nil || dir != filepath.Join(os.TempDir(), "krater", "state") {
		t.Errorf("without a scratch dir: %q, %v", dir, err)
	}
}

func TestTheJobsDirectoriesFallBackToTheScratchDir(t *testing.T) {
	locked := filepath.Join(t.TempDir(), "krater")
	refusing(t, locked)
	scratch := t.TempDir()
	t.Setenv("_CONDOR_SCRATCH_DIR", scratch)
	f := newFakeKrater(t)
	f.command = `case "$KRATER_CHECKPOINT_DIR" in "$_CONDOR_SCRATCH_DIR"/krater/checkpoints) ;; *) exit 9;; esac; ` +
		`echo x > "$KRATER_OUTPUT_DIR/o.txt"`
	cfg := f.cfg(t)
	cfg.CheckpointDir, cfg.OutputDir = filepath.Join(locked, "checkpoints"), filepath.Join(locked, "outputs")

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 || string(f.objects["outputs/o.txt"]) != "x\n" {
		t.Errorf("Run = %d, %v; outputs %v", code, err, keys(f.objects))
	}
}

func TestAFreshSlotWithNoStateRestoresFromStorage(t *testing.T) {
	// An HTCondor job evicted and run again lands on a new slot: an empty state dir, nothing on disk from the last run.
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/step-9.pt"] = []byte("weights")
	f.command = `test "$(cat "$KRATER_CHECKPOINT_DIR/step-9.pt")" = weights`
	cfg := f.cfg(t)
	cfg.StateDir = t.TempDir()

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want the checkpoint restored", code, err)
	}
}

func TestFlagFileWritesTheFileOnceAndTheBoxKeepsHeartbeating(t *testing.T) {
	f := newFakeKrater(t)
	f.kind = "box"
	flag := filepath.Join(t.TempDir(), "selfstop", "stop")
	var execs []string
	s, later := descriptorSelfStop(newFakeVast(t), &StartInfo{
		SelfStop: &SelfStopDescriptor{Method: "flag_file", Path: flag},
	}, &execs, 0)
	cfg := f.cfg(t)
	cfg.Home, cfg.WorkspaceDir, cfg.ProcNet = t.TempDir(), t.TempDir(), t.TempDir()
	cfg.SelfStop = s
	// The heartbeats touch the switch's contact with the real clock: fire well after it.
	*later = time.Now().Add(10 * time.Hour)
	beatsAtFire := make(chan int, 1)
	go func() {
		for f.beatCount() < 2 {
			time.Sleep(10 * time.Millisecond)
		}
		fire(s, later)
		first, _ := os.Stat(flag)
		fire(s, later) // done: not written again
		second, _ := os.Stat(flag)
		if first == nil || second == nil || !first.ModTime().Equal(second.ModTime()) {
			t.Errorf("flag %v then %v", first, second)
		}
		beatsAtFire <- f.beatCount()
	}()

	ctx, cancel := context.WithTimeout(context.Background(), 4500*time.Millisecond) // a box runs until stopped
	defer cancel()
	Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU)

	fired := <-beatsAtFire
	if data, err := os.ReadFile(flag); err != nil || !strings.Contains(string(data), "stop this machine") {
		t.Errorf("flag: %q, %v", data, err)
	}
	if !s.Fired() || len(execs) != 0 {
		t.Errorf("fired=%v, ran %v", s.Fired(), execs)
	}
	if f.beatCount() <= fired {
		t.Errorf("no heartbeat after the flag (%d at the flag, %d in all)", fired, f.beatCount())
	}
}

func TestFlagFileWithoutAUsablePathOnlyStopsTheCommand(t *testing.T) {
	var execs []string
	s, later := descriptorSelfStop(newFakeVast(t), &StartInfo{
		SelfStop: &SelfStopDescriptor{Method: "flag_file", Path: "relative/stop"},
	}, &execs, 0)
	stopped := 0
	s.Before(func() { stopped++ })

	out := capturedLog(func() { fire(s, later); fire(s, later) })

	if stopped != 1 || !strings.Contains(out, "can't use") || strings.Count(out, "can't use") != 1 {
		t.Errorf("stopped %d times; log %q", stopped, out)
	}
	if _, err := os.Stat("relative/stop"); err == nil {
		t.Error("wrote a relative flag")
	}
}

func TestARestartedRunnerKeepsTheFlagPath(t *testing.T) {
	path := filepath.Join(t.TempDir(), "selfstop.json")
	flag := filepath.Join(t.TempDir(), "stop")
	first := NewSelfStop(http.DefaultClient)
	first.StatePath = path
	first.Configure(&StartInfo{SelfStopAfterSeconds: 60, SelfStop: &SelfStopDescriptor{Method: "flag_file", Path: flag}})

	now := time.Now()
	s := NewSelfStop(http.DefaultClient)
	s.StatePath = path
	s.Contact = NewContact(now)
	s.Now = func() time.Time { return now.Add(time.Hour) }
	if !s.Load() {
		t.Fatal("found no kept settings")
	}
	s.Check(context.Background())

	if _, err := os.Stat(flag); err != nil {
		t.Errorf("no flag after a restart: %v", err)
	}
}

func (f *fakeKrater) beatCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.heartbeats)
}

// object is a stored object's content now.
func (f *fakeKrater) object(key string) []byte {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.objects[key]
}
