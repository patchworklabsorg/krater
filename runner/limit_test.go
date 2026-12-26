package main

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func quickLimits(t *testing.T) {
	stop, every := limitStopTime, limitEvery
	limitStopTime, limitEvery = time.Second, 50*time.Millisecond
	t.Cleanup(func() { limitStopTime, limitEvery = stop, every })
}

func in(seconds int) func(int) map[string]any {
	return func(int) map[string]any {
		return map[string]any{"in": seconds, "why": "max runtime of 60 minutes", "most": 600}
	}
}

func TestACommandIsStoppedInTimeForItsLimitAndItsFilesAreSaved(t *testing.T) {
	quickLimits(t)
	f := newFakeKrater(t)
	began := time.Now()
	f.limit = func(int) map[string]any { return in(int(time.Until(began.Add(4 * time.Second)).Seconds()))(0) }
	f.command = `trap 'echo last > "$KRATER_CHECKPOINT_DIR/last.txt"; exit 0' TERM
echo result > "$KRATER_OUTPUT_DIR/model.bin"; while :; do sleep 0.1; done`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	if took := time.Since(began); took < time.Second || took > 6*time.Second {
		t.Errorf("it ended after %s, with its limit at 4 s", took)
	}
	if fmt.Sprint(f.exitCodes, f.limitStops) != "[0] [saved true]" {
		t.Errorf("exit reports %v, %v; want one stop for the limit", f.exitCodes, f.limitStops)
	}
	if string(f.objects["outputs/model.bin"]) != "result\n" || string(f.objects["checkpoints/last.txt"]) != "last\n" {
		t.Errorf("not everything was saved: %v", keys(f.objects))
	}
}

func TestALimitThatWasRaisedMeanwhileStopsNothing(t *testing.T) {
	quickLimits(t)
	f := newFakeKrater(t)
	f.limit = func(beat int) map[string]any {
		if beat == 1 {
			return in(1)(beat)
		}
		return in(7200)(beat)
	}
	f.command = "sleep 2; exit 3"

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 3 || len(f.limitStops) != 0 {
		t.Fatalf("Run = %d, %v, limit stops %v; want the command's own 3", code, err, f.limitStops)
	}
	if len(f.heartbeats) < 2 {
		t.Error("Krater wasn't asked again before the stop")
	}
	if _, ok := f.heartbeats[0]["save_seconds"]; !ok {
		t.Errorf("a heartbeat doesn't say that this runner saves in time: %v", f.heartbeats[0])
	}
}

func TestACommandThatEndsWhileKraterIsAskedReportsItsOwnExit(t *testing.T) {
	quickLimits(t)
	f := newFakeKrater(t)
	f.limit = in(1)
	f.slowBeat = 2 // the question before the stop
	f.command = "sleep 0.7"

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 || fmt.Sprint(f.exitCodes) != "[0]" || len(f.limitStops) != 0 {
		t.Fatalf("Run = %d, %v, exits %v, limit stops %v; want its own 0", code, err, f.exitCodes, f.limitStops)
	}
	if len(f.heartbeats) < 2 {
		t.Error("Krater was never asked, so this tested nothing")
	}
}

func TestAnOlderKraterNamesNoLimit(t *testing.T) {
	quickLimits(t)
	f := newFakeKrater(t)
	f.command = "sleep 1"
	if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	if len(f.limitStops) != 0 {
		t.Error("it was stopped for a limit that nobody named")
	}
}

func TestTheSaveIsTimedByWhatIsUnsavedAndHowFastItUploads(t *testing.T) {
	dir := t.TempDir()
	write := func(name string, size int) {
		if err := os.WriteFile(filepath.Join(dir, name), make([]byte, size), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	s := NewSyncer(nil, "outputs", dir, nil)
	speed := &uploadSpeed{}
	l := &limitClock{syncers: []*Syncer{s}, speed: speed}
	if got := l.needs(); got != limitStopTime {
		t.Errorf("with nothing to save it needs %s", got)
	}
	write("a.bin", 10e6)
	write("b.bin.tmp", 1)
	usual := l.needs()
	speed.note(100, time.Hour) // too small to say anything
	if l.needs() != usual {
		t.Error("a tiny upload changed the speed")
	}
	speed.note(10e6, 10*time.Second) // 1 MB a second
	if got := l.needs() - limitStopTime; got < 11*time.Second || got > 13*time.Second {
		t.Errorf("10 MB at 1 MB/s takes %s", got)
	}
	info, _ := os.Stat(filepath.Join(dir, "a.bin"))
	s.uploaded["a.bin"] = stampOf(info)
	if files, size := s.Unsaved(); files != 0 || size != 0 {
		t.Errorf("%d files, %d bytes unsaved; all of it is stored", files, size)
	}
	s.mu.Lock() // a push runs
	s.goingFiles.Store(2)
	s.goingBytes.Store(7)
	if files, size := s.Unsaved(); files != 2 || size != 7 {
		t.Errorf("during a push: %d files, %d bytes", files, size)
	}
	s.mu.Unlock()
}

func TestTheClockNeverStopsMoreThanTheMostAhead(t *testing.T) {
	quickLimits(t)
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "a.bin"), make([]byte, 8<<20), 0o600); err != nil {
		t.Fatal(err)
	}
	speed := &uploadSpeed{bytes: 1000} // hours
	l := &limitClock{syncers: []*Syncer{NewSyncer(nil, "outputs", dir, nil)}, speed: speed}
	l.heard(&Reply{Limit: &LimitReply{In: 3, Why: "spend cap of $3.00", Most: 1}})
	began, said := time.Now(), ""
	l.watch(make(chan struct{}), func() {}, func(why string) { said = why })
	if took := time.Since(began); took < 1900*time.Millisecond || took > 3*time.Second {
		t.Errorf("stopped after %s, not a second before the 3", took)
	}
	if !stoppedForLimit(said) || !strings.Contains(said, "spend cap of $3.00") {
		t.Errorf("said %q", said)
	}
}
