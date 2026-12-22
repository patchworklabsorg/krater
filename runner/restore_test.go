package main

import (
	"context"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func shortWindows(t *testing.T, window time.Duration) {
	first, ckpt, in, ws := retryFirstWait, checkpointRestoreWindow, inputRestoreWindow, workspaceRestoreWindow
	retryFirstWait = 10 * time.Millisecond
	checkpointRestoreWindow, inputRestoreWindow, workspaceRestoreWindow = window, window, window
	t.Cleanup(func() {
		retryFirstWait, checkpointRestoreWindow, inputRestoreWindow, workspaceRestoreWindow = first, ckpt, in, ws
	})
}

func TestAResumedJobWaitsForStorageRatherThanStartingOver(t *testing.T) {
	shortWindows(t, 10*time.Second)
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/latest.pt"] = []byte("step-900")
	f.storageGetFails = 3
	f.command = `test "$(cat "$KRATER_CHECKPOINT_DIR/latest.pt")" = step-900`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want the command to find its checkpoint", code, err)
	}
}

func TestAResumedJobNeverRunsWithoutItsCheckpoints(t *testing.T) {
	shortWindows(t, 50*time.Millisecond)
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/latest.pt"] = []byte("step-900")
	f.unreadable = "checkpoints/latest.pt"
	f.command = `echo step-1 > "$KRATER_CHECKPOINT_DIR/latest.pt"`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err == nil || code != SetupFailed {
		t.Fatalf("Run = %d, %v; want %d and an error", code, err, SetupFailed)
	}
	if got := string(f.objects["checkpoints/latest.pt"]); got != "step-900" {
		t.Errorf("the stored checkpoint is now %q", got)
	}
	if len(f.setupErrors) != 1 || !strings.Contains(f.setupErrors[0], "restoring the job's checkpoints failed") {
		t.Errorf("Krater was told %q", f.setupErrors)
	}
}

func TestAFirstRunStartsWithoutWaitingForStorage(t *testing.T) {
	f := newFakeKrater(t) // the real windows: a retry here would hang the test
	f.objects["checkpoints/odd.pt"] = []byte("x")
	f.unreadable = "checkpoints/odd.pt"
	f.command = "true"

	if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
}

func TestInputsAreTriedAgainAfterAStorageError(t *testing.T) {
	shortWindows(t, 10*time.Second)
	f := newFakeKrater(t)
	f.inputs = true
	f.objects["inputs/train.csv"] = []byte("rows")
	f.storageGetFails = 2
	f.command = `test "$(cat "$KRATER_INPUT_DIR/train.csv")" = rows`

	if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0, nil", code, err)
	}
}

func TestAMachineThatCannotTakeTheFilesIsNotTriedAgain(t *testing.T) {
	shortWindows(t, time.Hour)
	f := newFakeKrater(t)
	f.objects["checkpoints/model/latest.pt"] = []byte("x")
	dir := t.TempDir()
	os.WriteFile(filepath.Join(dir, "model"), []byte("a file where the folder must go"), 0o644)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}

	_, err := restoreFully(context.Background(), NewSyncer(api, "checkpoints", dir, http.DefaultClient), time.Hour)

	if err == nil {
		t.Fatal("want an error")
	}
}

func TestATransferErrorDoesNotQuoteThePresignedURL(t *testing.T) {
	s := NewSyncer(nil, "checkpoints", t.TempDir(), http.DefaultClient)

	err := s.download(context.Background(), "http://127.0.0.1:1/bucket/key?X-Amz-Signature=secret", filepath.Join(s.Dir, "a"))

	if err == nil || strings.Contains(err.Error(), "secret") {
		t.Errorf("error: %v", err)
	}
	if errors.Unwrap(err) == nil {
		t.Errorf("the cause is lost: %v", err)
	}
}
