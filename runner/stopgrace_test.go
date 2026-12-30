package main

import (
	"context"
	"errors"
	"net/http"
	"testing"
	"time"
)

// shortStops makes the waits of a stop short enough for a test.
func shortStops(t *testing.T) {
	wait, reserve, upload, kill := stopWait, uploadReserve, uploadMargin, killMargin
	t.Cleanup(func() { stopWait, uploadReserve, uploadMargin, killMargin = wait, reserve, upload, kill })
	stopWait, uploadReserve, uploadMargin, killMargin = time.Second, 2*time.Second, 200*time.Millisecond, 200*time.Millisecond
}

// graceRun runs a command that needs two seconds after its SIGTERM to save, with a grace of 4 seconds, and stops it
// with `req` after a moment. It says whether the command's last save was stored.
func graceRun(t *testing.T, req StopRequest) bool {
	shortStops(t)
	f := newFakeKrater(t)
	f.stopGraceSeconds = 4
	stops := make(chan StopRequest, 1)
	cfg := onHost(t, f, &plainSandbox{}, stops)
	f.command = `trap 'sleep 2; echo saved > ` + cfg.CheckpointDir + `/last; exit 0' TERM; while :; do sleep 0.1; done`
	time.AfterFunc(700*time.Millisecond, func() {
		if !req.By.IsZero() {
			req.By = time.Now().Add(time.Until(req.By))
		}
		stops <- req
	})
	if _, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil &&
		!errors.Is(err, errInterrupted) {
		t.Fatalf("Run: %v", err)
	}
	return string(f.object("checkpoints/last")) == "saved\n"
}

func TestAJobThatTheAgentStopsHasItsGraceToSave(t *testing.T) {
	if !graceRun(t, StopRequest{Why: "needed", Interrupted: true, By: time.Now().Add(10 * time.Second), Grace: true}) {
		t.Error("the command was killed before the end of its grace, or its save wasn't uploaded")
	}
}

func TestAMachineThatMustBeClearSoonGivesNoGrace(t *testing.T) {
	if graceRun(t, StopRequest{Why: "needed", Interrupted: true, By: time.Now().Add(10 * time.Second)}) {
		t.Error("the command had its grace, though the machine must be clear")
	}
}

func TestAGraceLeavesTheLastUploadsTheirTime(t *testing.T) {
	shortStops(t)
	now := time.Now()
	first, end := now.Add(stopWait), now.Add(10*time.Second)
	w := &stopWatch{}
	if got := w.killBy(first, end); !got.Equal(end) {
		t.Errorf("no moment to be clear: killed at +%s, want the whole grace", got.Sub(now))
	}
	w.by = now.Add(6 * time.Second) // uploads need 2 s before it
	if got := w.killBy(first, end); !got.Equal(now.Add(4 * time.Second)) {
		t.Errorf("killed at +%s, want +4s", got.Sub(now))
	}
	w.by = now.Add(2 * time.Second) // too soon for any grace: as without one
	if got := w.killBy(first, end); !got.Equal(first) {
		t.Errorf("killed at +%s, want +%s", got.Sub(now), first.Sub(now))
	}
	w.by = now.Add(time.Second) // sooner still: the moment to be clear wins, as before
	if got := w.killBy(first, end); !got.Equal(w.by.Add(-uploadMargin - killMargin)) {
		t.Errorf("killed at +%s, want +%s", got.Sub(now), w.by.Add(-uploadMargin-killMargin).Sub(now))
	}
	w.by = now.Add(time.Hour) // without a grace nothing changes
	if got := w.killBy(first, first); !got.Equal(first) {
		t.Errorf("without a grace killed at +%s", got.Sub(now))
	}
}
