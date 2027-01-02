package main

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"testing"
	"time"
)

// rotating is the checkpoint folder of a job on one machine. Its files' times go up by a minute for each `write`.
type rotating struct {
	t   *testing.T
	f   *fakeKrater
	s   *Syncer
	now time.Time
}

func newRotating(t *testing.T) *rotating {
	f := newFakeKrater(t)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", t.TempDir(), http.DefaultClient)
	s.Rotation = &rotation{}
	return &rotating{t, f, s, time.Now().Add(-time.Hour)}
}

func (r *rotating) write(names ...string) {
	r.t.Helper()
	r.now = r.now.Add(time.Minute)
	for _, name := range names {
		local := filepath.Join(r.s.Dir, filepath.FromSlash(name))
		must(r.t, os.MkdirAll(filepath.Dir(local), 0o755))
		must(r.t, os.WriteFile(local, []byte(name+r.now.String()), 0o644))
		must(r.t, os.Chtimes(local, r.now, r.now))
	}
}

func (r *rotating) remove(name string) {
	r.t.Helper()
	must(r.t, os.RemoveAll(filepath.Join(r.s.Dir, filepath.FromSlash(name))))
}

func (r *rotating) timed(times int) {
	r.t.Helper()
	for range times {
		if _, err := r.s.PushTimed(context.Background()); err != nil {
			r.t.Fatal(err)
		}
	}
}

func (r *rotating) stored(want ...string) {
	r.t.Helper()
	wantStored(r.t, r.f, want...)
}

func TestADeletedCheckpointLeavesStorageOnceANewerOneIsSafe(t *testing.T) {
	for _, names := range [][2]string{
		{"checkpoint-100/model", "checkpoint-200/model"},             // Hugging Face
		{"run/checkpoint-100/a/model", "run/checkpoint-200/a/model"}, // in a folder of its own
		{"epoch=1-step=100.ckpt", "epoch=2-step=200.ckpt"},           // Lightning
		{"ckpt_9.pt", "ckpt_10.pt"},                                  // not in the order of their names
	} {
		r := newRotating(t)
		r.write(names[0], "config.json")
		r.timed(1)
		r.write(names[1])
		r.remove(names[0])
		r.timed(1)
		r.stored(names[0], names[1], "config.json")
		r.timed(1)
		r.stored(names[1], "config.json")
		r.timed(1)
		if len(r.f.deleted) != 1 {
			t.Errorf("deleted %v: once is enough", r.f.deleted)
		}
	}
}

func TestInAJailToo(t *testing.T) {
	r := newRotating(t)
	r.s, _, _ = jailedSyncer(t, r.f)
	r.s.Rotation = &rotation{}
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	must(t, os.RemoveAll(filepath.Join(r.s.Dir, "checkpoint-100")))
	r.timed(2)
	r.stored("checkpoint-200/model")
}

// Many programs delete the old one first. Until the new one is whole, the old one in storage is all that the job has.
func TestTheOldOneStaysWhileTheNewOneIsWritten(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model", "checkpoint-100/optimizer")
	r.timed(1)
	r.remove("checkpoint-100")
	r.timed(3)
	r.stored("checkpoint-100/model", "checkpoint-100/optimizer")
	r.write("checkpoint-200/model", "checkpoint-200/optimizer.tmp")
	r.timed(3) // a file with a temporary name says that it isn't done
	r.write("checkpoint-200/part")
	r.remove("checkpoint-200/optimizer.tmp")
	r.timed(1) // it grew since the last one
	r.stored("checkpoint-100/model", "checkpoint-100/optimizer", "checkpoint-200/model", "checkpoint-200/part")
	r.timed(1)
	r.stored("checkpoint-200/model", "checkpoint-200/part")
}

func TestASaveBetweenTwoTimedPushesDoesntCount(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.remove("checkpoint-100")
	r.timed(1)
	r.write("checkpoint-200/model") // half of it, and Krater asks for a save right now
	pushed(t, r.s)
	r.timed(1)
	r.stored("checkpoint-100/model", "checkpoint-200/model")
	r.timed(1)
	r.stored("checkpoint-200/model")
}

func TestWhatHasNoNewerOneLikeItStays(t *testing.T) {
	r := newRotating(t)
	r.write("best.pt", "step-1.pt", "epoch-1.pt")
	r.write("old-7/model", "old-8/model")
	r.timed(1)
	r.write("last.pt", "step-2.pt", "log-9.txt")
	for _, name := range []string{"best.pt", "epoch-1.pt", "old-8"} { // old-7 is older than what went
		r.remove(name)
	}
	r.timed(4)
	r.stored("best.pt", "last.pt", "step-1.pt", "step-2.pt", "epoch-1.pt", "log-9.txt", "old-7/model", "old-8/model")

	entries, err := os.ReadDir(r.s.Dir)
	must(t, err)
	for _, entry := range entries { // the program cleans up after itself
		r.remove(entry.Name())
	}
	r.timed(4)
	if len(r.f.deleted) != 0 {
		t.Errorf("%v went from storage", r.f.deleted)
	}
}

func TestOnlyTheTimerFrees(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	r.remove("checkpoint-100")
	r.timed(1)
	for range 3 { // the last push, or one before the machine is taken away
		pushed(t, r.s)
	}
	r.stored("checkpoint-100/model", "checkpoint-200/model")
}

// A full storage refuses the newest one each time. What was replaced before makes room for it.
func TestAFullStorageGetsRoom(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.write("checkpoint-200/model")
	r.timed(1)
	r.write("checkpoint-300/model")
	r.remove("checkpoint-100")
	refuseUpload(r.f, "checkpoint-300/model")
	for range 2 {
		if _, err := r.s.PushTimed(context.Background()); err == nil {
			t.Error("the refused upload isn't reported")
		}
	}
	r.stored("checkpoint-200/model")

	r.remove("checkpoint-200") // and the only whole one in storage stays
	for range 3 {
		_, _ = r.s.PushTimed(context.Background())
	}
	r.stored("checkpoint-200/model")
}

func TestALinkInItsPlaceIsNoDeletion(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	elsewhere := t.TempDir()
	r.remove("checkpoint-100")
	if err := os.Symlink(elsewhere, filepath.Join(r.s.Dir, "checkpoint-100")); err != nil {
		t.Skip(err)
	}
	r.timed(4)
	r.stored("checkpoint-100/model", "checkpoint-200/model")
}

func TestOneThatComesBackGoesUpAgain(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	r.remove("checkpoint-100")
	r.timed(2)
	r.stored("checkpoint-200/model")
	r.write("checkpoint-100/model")
	r.timed(1)
	r.stored("checkpoint-100/model", "checkpoint-200/model")
}

func TestAFailedDeleteIsTriedAgain(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	r.remove("checkpoint-100")
	r.timed(1)
	r.f.mu.Lock()
	r.f.deleteFails = 1
	r.f.mu.Unlock()
	r.timed(1)
	r.stored("checkpoint-100/model", "checkpoint-200/model")
	r.timed(1)
	r.stored("checkpoint-200/model")
}

func TestAPartWalkFreesNothing(t *testing.T) {
	r := newRotating(t)
	r.s, _, _ = jailedSyncer(t, r.f)
	r.s.Rotation = &rotation{}
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model", "a/b/c/d")
	r.remove("checkpoint-100")
	lower(t, &jailMaxDepth, 2)
	for range 3 {
		_, _ = r.s.PushTimed(context.Background())
	}
	if len(r.f.deleted) != 0 {
		t.Errorf("part of the folder wasn't looked at, and %v went", r.f.deleted)
	}
}

// A restart on the same machine, or another one: what is stored comes back, and the program deletes it again.
func TestANewRunnerFreesOnlyWhatItSawHere(t *testing.T) {
	r := newRotating(t)
	r.write("checkpoint-100/model")
	r.timed(1)
	r.write("checkpoint-200/model")
	r.remove("checkpoint-100")
	r.timed(1)

	next := NewSyncer(r.s.API, "checkpoints", t.TempDir(), http.DefaultClient)
	next.Rotation = &rotation{}
	r.s = next
	r.write("checkpoint-300/model")
	r.timed(3) // before a restore: the two older ones were never here
	r.stored("checkpoint-100/model", "checkpoint-200/model", "checkpoint-300/model")
	if _, err := next.Restore(context.Background()); err != nil {
		t.Fatal(err)
	}
	r.timed(1)
	r.now = time.Now()
	r.write("checkpoint-400/model")
	r.remove("checkpoint-100")
	r.remove("checkpoint-200")
	r.timed(2)
	r.stored("checkpoint-300/model", "checkpoint-400/model")
}

// The whole runner: it frees only when Krater says that it may.
func TestTheRunnerFreesOnlyWhenKraterAllowsIt(t *testing.T) {
	for _, allowed := range []bool{true, false} {
		f := newFakeKrater(t)
		f.freesCheckpoints, f.syncSeconds = allowed, 1
		f.command = `cd "$KRATER_CHECKPOINT_DIR" && echo a > ckpt-1.pt && sleep 2 && echo b > ckpt-2.pt && rm ckpt-1.pt && sleep 5`
		if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
			t.Fatal(code, err)
		}
		f.mu.Lock()
		_, old := f.objects["checkpoints/ckpt-1.pt"]
		_, newer := f.objects["checkpoints/ckpt-2.pt"]
		f.mu.Unlock()
		if old == allowed || !newer {
			t.Errorf("allowed %v: the old one is stored: %v, the new one: %v", allowed, old, newer)
		}
	}
}
