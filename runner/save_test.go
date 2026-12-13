package main

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// longestGap returns the longest time between two heartbeats the fake received, given when each arrived.
func longestGap(at []time.Time) time.Duration {
	var gap time.Duration
	for i := 1; i < len(at); i++ {
		gap = max(gap, at[i].Sub(at[i-1]))
	}
	return gap
}

// Production, 2026-12-12: a box's timed save took over 30 minutes, the runner sent no heartbeat meanwhile, and
// Krater stopped the box as lost.
func TestABoxKeepsSendingHeartbeatsWhileASaveIsSlow(t *testing.T) {
	f := newFakeKrater(t)
	f.putDelay = 2500 * time.Millisecond
	var beats []time.Time
	f.onBeat = func() { beats = append(beats, time.Now()) }

	runTimedBox(t, f, 5*time.Second)

	f.mu.Lock()
	defer f.mu.Unlock()
	if string(f.objects["workspace/notes.txt"]) != "notes" {
		t.Fatalf("the slow save didn't finish: %v", keys(f.objects))
	}
	if gap := longestGap(beats); gap > 1700*time.Millisecond || len(beats) < 4 {
		t.Errorf("%d heartbeats, longest gap %s: heartbeats (every second) must go on during a 2.5 s save", len(beats), gap)
	}
}

// Krater asks for a stop-save while a timed save is running: the box saves again once it ends, so a file changed
// after the timed save began is stored before the confirmation.
func TestAStopSaveAskedForDuringATimedSaveRunsAfterIt(t *testing.T) {
	f := newFakeKrater(t)
	f.kind = "box"
	f.syncSeconds = 1
	f.syncAt = 3
	f.putDelay = 800 * time.Millisecond
	cfg := f.cfg(t)
	cfg.Home, cfg.WorkspaceDir, cfg.ProcNet = t.TempDir(), t.TempDir(), t.TempDir()
	notes := filepath.Join(cfg.WorkspaceDir, "notes.txt")
	os.WriteFile(notes, []byte("old"), 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	go func() {
		// While the first timed save (from about 1 s) is still uploading.
		time.Sleep(1500 * time.Millisecond)
		os.WriteFile(notes, []byte("newer"), 0o644)
	}()

	if _, err := Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil {
		t.Fatal(err)
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.synced != 1 || f.wsAtSync != "newer" {
		t.Errorf("synced %d with /workspace notes %q: the stop-save must store what changed during the timed one",
			f.synced, f.wsAtSync)
	}
}

func TestAStalledUploadIsAbandonedAndTriedAgain(t *testing.T) {
	quickRetries(t, time.Second)
	old := stallTimeout
	stallTimeout = 300 * time.Millisecond
	t.Cleanup(func() { stallTimeout = old })
	f := newFakeKrater(t)
	f.hangPuts.Store(1)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "x.txt"), "x", 0o644)
	s := workspaceSyncer(f, dir)
	s.Restore(context.Background())

	began := time.Now()
	_, err := s.Push(context.Background())

	if err != nil {
		t.Fatal(err)
	}
	if took := time.Since(began); took > 3*time.Second {
		t.Errorf("took %s", took)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if string(f.objects["workspace/x.txt"]) != "x" {
		t.Errorf("objects %v", keys(f.objects))
	}
}

// Production, 2026-12-12: the storage proxy broke an HTTP/2 stream halfway through a part, and the save failed.
func TestAConnectionBrokenMidUploadIsTriedAgain(t *testing.T) {
	quickRetries(t, time.Second)
	f := newFakeKrater(t)
	f.breakPuts.Store(2)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "x.txt"), "some bytes", 0o644)
	s := workspaceSyncer(f, dir)
	s.Restore(context.Background())

	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if string(f.objects["workspace/x.txt"]) != "some bytes" {
		t.Errorf("objects %v", keys(f.objects))
	}
}

func TestAnUploadThatKeepsBreakingFailsInsteadOfHanging(t *testing.T) {
	quickRetries(t, time.Second)
	f := newFakeKrater(t)
	f.breakPuts.Store(100)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "x.txt"), "x", 0o644)
	s := workspaceSyncer(f, dir)
	s.Restore(context.Background())

	if _, err := s.Push(context.Background()); err == nil {
		t.Fatal("a push whose every try broke succeeded")
	}
	// putTries for the file, and as many again for the manifest the save still writes.
	if used := 100 - int(f.breakPuts.Load()); used < putTries || used > 2*putTries {
		t.Errorf("%d tries, want %d for each upload", used, putTries)
	}
}
