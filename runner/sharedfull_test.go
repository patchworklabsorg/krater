package main

import (
	"context"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// overfull runs a job that saves a checkpoint, and is stopped because its project's shared folder is over the limit.
// `early` stops it before its command runs.
func overfull(t *testing.T, f *fakeKrater, early bool) (int, error) {
	cfg := f.cfg(t)
	started := filepath.Join(t.TempDir(), "started")
	f.command = `echo saved > "$KRATER_CHECKPOINT_DIR/c.txt"; trap 'exit 0' TERM; touch ` + started + `; while :; do sleep 0.1; done`
	stops := make(chan StopRequest, 1)
	cfg.Stops = stops
	req := StopRequest{Why: "stopping the command: " + errShared.Error(), Interrupted: true, Shared: true}
	if early {
		stops <- req
		f.objects["checkpoints/old.txt"], f.unreadable, f.resumed = []byte("x"), "checkpoints/old.txt", true
	} else {
		go func() {
			for end := time.Now().Add(20 * time.Second); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
				if _, err := os.Stat(started); err == nil {
					break
				}
			}
			stops <- req
		}()
	}
	return Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
}

func TestAFullSharedFolderMovesTheJobUntilKraterEndsIt(t *testing.T) {
	was := sharedFullTry
	sharedFullTry = time.Second
	defer func() { sharedFullTry = was }()
	for name, c := range map[string]struct {
		end    string
		status int
		moves  bool
		asked  int
	}{
		"goes on elsewhere": {moves: true, asked: 1},
		"ends":              {end: "3 times in a row", asked: 1},
		"an older Krater":   {status: 404, moves: true, asked: 1},
		"Krater is down":    {status: 503, moves: true, asked: 2},
	} {
		for _, early := range []bool{false, true} {
			f := newFakeKrater(t)
			f.sharedEnd, f.sharedStatus = c.end, c.status
			code, err := overfull(t, f, early)
			f.mu.Lock()
			if moved := code == ExitInterrupted && errors.Is(err, errInterrupted) && len(f.exitCodes) == 0; moved != c.moves {
				t.Errorf("%s (early: %v): %d, %v, exits %v", name, early, code, err, f.exitCodes)
			}
			if !c.moves && len(f.exitCodes) != 1 {
				t.Errorf("%s (early: %v): Krater heard of %d ends", name, early, len(f.exitCodes))
			}
			if f.sharedAsked != c.asked {
				t.Errorf("%s (early: %v): asked %d times", name, early, f.sharedAsked)
			}
			if saved := string(f.objects["checkpoints/c.txt"]); !early && saved != "saved\n" {
				t.Errorf("%s: the checkpoint is not stored: %q", name, saved)
			}
			f.mu.Unlock()
		}
	}
}
