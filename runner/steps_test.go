package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// A step counts as whole by its DONE, on a machine, in a copy and in storage. These tests break saves, uploads, deletes
// and fetches halfway, and look that no DONE ever speaks for files that are missing or of another run.

func put(t *testing.T, dir, name, content string) {
	t.Helper()
	path := filepath.Join(dir, filepath.FromSlash(name))
	must(t, os.MkdirAll(filepath.Dir(path), 0o755))
	must(t, os.WriteFile(path, []byte(content), 0o644))
}

// afterWalk does something once, after the next look at a whole folder: what a job does between a look and an upload.
type afterWalk struct {
	tree
	then func()
}

func (a *afterWalk) WalkDir(dir string, fn fs.WalkDirFunc) error {
	err := a.tree.WalkDir(dir, fn)
	if then := a.then; then != nil {
		a.then = nil
		then()
	}
	return err
}

// Machine 2 uploaded the weights of a run that was given up, and the new run's step 8 reached another machine before
// storage. The machine that takes its place gets the new weights from there. The old ones have the same size.
func TestAStepFromAMachineIsntFinishedInStorageWithOldFiles(t *testing.T) {
	f := newFakeKrater(t)
	f.objects["checkpoints/step-8/model"] = []byte("old")
	s := stepSyncer(f, t.TempDir())
	s.Later = true
	if _, err := s.Restore(context.Background()); err != nil {
		t.Fatal(err)
	}
	put(t, s.Dir, "step-8/model", "new")
	put(t, s.Dir, "step-8/DONE", "")
	s.adopt(8)
	pushed(t, s)
	if got := string(f.object("checkpoints/step-8/model")); got != "new" {
		t.Errorf("the finished step in storage has the %s weights", got)
	}
}

func TestAStepThatIsStoredWholeDoesntGoUpAgain(t *testing.T) {
	f := newFakeKrater(t)
	f.objects["checkpoints/step-8/model"], f.objects["checkpoints/step-8/DONE"] = []byte("one"), []byte{}
	s := stepSyncer(f, t.TempDir())
	s.Later = true
	if _, err := s.Restore(context.Background()); err != nil {
		t.Fatal(err)
	}
	put(t, s.Dir, "step-8/model", "one")
	put(t, s.Dir, "step-8/DONE", "")
	s.adopt(8)
	if n, err := s.Push(context.Background()); n != 0 || err != nil {
		t.Errorf("Push = %d, %v", n, err)
	}
}

// `rm -r step-1` takes the weights before the DONE.
func TestAStepThatIsBeingDeletedIsntFinishedInStorage(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 1)
	s.Files = &afterWalk{osTree{}, func() { must(t, os.Remove(filepath.Join(s.Dir, "step-1", "model"))) }}
	_, _ = s.Push(context.Background())
	if f.object("checkpoints/step-1/DONE") != nil {
		t.Error("a step without its weights is finished in storage")
	}
	dropStep(t, s.Dir, 1)
	pushed(t, s)
	wantStored(t, f)
}

// Krater destroys a machine that confirmed its save (saveCheckpoints), so a push must say that a step isn't finished.
func TestAPushSaysThatAStepIsntFinished(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 1)
	s.Files = &afterWalk{osTree{}, func() { put(t, s.Dir, "step-1/DONE", "again") }}
	if _, err := s.Push(context.Background()); err == nil && f.object("checkpoints/step-1/DONE") == nil {
		t.Error("the step's DONE isn't stored, and the push says that all is")
	}
	pushed(t, s)
	wantStored(t, f, "step-1/model", "step-1/DONE")
	// One that is gone again is nothing to wait for.
	writeSteps(t, s.Dir, 2)
	s.Files = &afterWalk{osTree{}, func() { dropStep(t, s.Dir, 2) }}
	pushed(t, s)
}

func TestAStepThatTheRunnerCantSeeWholeIsntFinishedInStorage(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, _ := jailedSyncer(t, f)
	s.Steps = true
	writeSteps(t, dir, 1)
	put(t, dir, "step-1/a/b/c/shard", "x")
	lower(t, &jailMaxDepth, 3)
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the push says that all is stored")
	}
	if f.object("checkpoints/step-1/DONE") != nil {
		t.Error("a step without one of its files is finished in storage")
	}
}

// The run that was given up wrote its step 8 in more files.
func TestAStepInStorageHasNoFilesOfAnotherSave(t *testing.T) {
	f := newFakeKrater(t)
	f.objects["checkpoints/step-8/model"], f.objects["checkpoints/step-8/more"] = []byte("old"), []byte("old")
	s := stepSyncer(f, t.TempDir())
	s.Later = true
	if _, err := s.Restore(context.Background()); err != nil {
		t.Fatal(err)
	}
	writeSteps(t, s.Dir, 8)
	pushed(t, s)
	wantStored(t, f, "step-8/model", "step-8/DONE")
}

// A job that goes on from step 8 may write step 8 again. New and old files never stand under the old DONE.
func TestAStoredStepThatIsWrittenAgainIsntWholeUntilAllOfItIsStored(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 8)
	put(t, s.Dir, "step-8/more", "x")
	pushed(t, s)
	put(t, s.Dir, "step-8/model", "new")
	put(t, s.Dir, "step-8/more", "new")
	refuseUpload(f, "step-8/more")
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the refused upload isn't reported")
	}
	if f.object("checkpoints/step-8/DONE") != nil {
		t.Error("one new file and one old one pass for a whole step")
	}
	refuseUpload(f, "")
	pushed(t, s) // though its DONE is the one from before

	put(t, s.Dir, "step-8/note", "added") // changes nothing of what is there
	refuseUpload(f, "step-8/note")
	if _, err := s.Push(context.Background()); err == nil || f.object("checkpoints/step-8/DONE") == nil {
		t.Errorf("a file beside a whole step was refused: %v", err)
	}
	must(t, os.Remove(filepath.Join(s.Dir, "step-8", "note")))
	wantStored(t, f, "step-8/model", "step-8/more", "step-8/DONE")
	// Written again in other files.
	dropStep(t, s.Dir, 8)
	put(t, s.Dir, "step-8/part-1", "new")
	put(t, s.Dir, "step-8/part-2", "new")
	put(t, s.Dir, "step-8/DONE", "again")
	refuseUpload(f, "step-8/part-2")
	if _, err := s.Push(context.Background()); err == nil || f.object("checkpoints/step-8/DONE") != nil {
		t.Errorf("files of two saves stand under the old DONE: %v", err)
	}
	refuseUpload(f, "")
	pushed(t, s)
	wantStored(t, f, "step-8/part-1", "step-8/part-2", "step-8/DONE")
}

// When only machine 1 saves, the machines never have a step in common, and there is none to keep for the others.
func TestAFullStoreOfOneMachineThatSavesAloneMakesRoom(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	team := &clusterTeam{round: 1, checkpoints: s}
	s.MayGo = team.mayGo
	writeSteps(t, s.Dir, 1, 2)
	pushed(t, s)
	dropStep(t, s.Dir, 1)
	writeSteps(t, s.Dir, 3)
	refuseUpload(f, "step-3/model")
	_, _ = s.Push(context.Background())
	wantStored(t, f, "step-1/model", "step-1/DONE", "step-2/model", "step-2/DONE") // Krater hasn't said that there is none
	team.heard(&Reply{Cluster: &ClusterReply{Round: 1, State: "going", Keep: []int64{}}})
	_, _ = s.Push(context.Background())
	wantStored(t, f, "step-2/model", "step-2/DONE")
}

// A name that Krater never takes comes back with each push, and has nothing to do with room.
func TestABadNameMakesNoRoom(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	one, two := int64(1), int64(2)
	team := &clusterTeam{stored: &one, safe: &two, closed: true}
	s.MayGo = team.mayGo
	writeSteps(t, s.Dir, 1)
	pushed(t, s)
	dropStep(t, s.Dir, 1)
	writeSteps(t, s.Dir, 2)
	put(t, s.Dir, "best (1).pt", "x")
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the refused upload isn't reported")
	}
	wantStored(t, f, "step-1/model", "step-1/DONE", "step-2/model", "step-2/DONE")
}

// A fetch that broke, or `rm -r step-8` halfway, leaves files without a DONE.
func TestHalfAStepHereDoesntSpoilAWholeOneInStorage(t *testing.T) {
	f := newFakeKrater(t)
	f.objects["checkpoints/step-8/model"], f.objects["checkpoints/step-8/DONE"] = []byte("whole"), []byte{}
	s := stepSyncer(f, t.TempDir())
	s.Later = true
	if _, err := s.Restore(context.Background()); err != nil {
		t.Fatal(err)
	}
	put(t, s.Dir, "step-8/model", "half")
	pushed(t, s)
	if got := string(f.object("checkpoints/step-8/model")); got != "whole" || f.object("checkpoints/step-8/DONE") == nil {
		t.Errorf("storage has step 8 with %q", got)
	}
	put(t, s.Dir, "step-8/DONE", "") // the job wrote it again
	pushed(t, s)
	if got := string(f.object("checkpoints/step-8/model")); got != "half" || f.object("checkpoints/step-8/DONE") == nil {
		t.Errorf("storage has step 8 with %q", got)
	}
}

// A run that was given up leaves nothing in the folders that the next one writes, also of a step that it didn't finish or
// that the job made read-only.
func TestAGivenUpStepLeavesNoFilesForTheNextRun(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(1)
	from := int64(7)
	c.resume = &from
	one := c.start(t, 1, `ls $DIR > $DIR/../outputs/seen; mkdir $DIR/step-8; echo new > $DIR/step-8/model; touch $DIR/step-8/DONE`,
		func(m *memberRun) {
			for _, name := range []string{"step-7/model", "step-7/DONE", "step-8/model", "step-8/more", "step-8/DONE", "step-9/half", "other/x"} {
				put(t, m.cfg.CheckpointDir, name, "old")
			}
			must(t, os.Chmod(filepath.Join(m.cfg.CheckpointDir, "step-8"), 0o500))
		})
	one.wait(t)
	if got := string(one.f.object("outputs/seen")); got != "other\nstep-7\n" || one.code != 0 {
		t.Errorf("the command ended with %d, and saw %q", one.code, got)
	}
	if one.f.object("checkpoints/step-8/more") != nil {
		t.Error("a file of the old step 8 is stored with the new one")
	}
}

// Without a step to go on from, a job may have a way of its own to mark what is whole: only the DONEs go.
func TestAJobWithoutACommonStepKeepsItsFiles(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(1)
	one := c.start(t, 1, `cd $DIR; ls -d */* > ../outputs/seen`, func(m *memberRun) {
		put(t, m.cfg.CheckpointDir, "step-1/model", "x")
		put(t, m.cfg.CheckpointDir, "step-2/model", "x")
		put(t, m.cfg.CheckpointDir, "step-2/DONE", "")
	})
	one.wait(t)
	if got := string(one.f.object("outputs/seen")); got != "step-1/model\nstep-2/model\n" {
		t.Errorf("the command saw %q", got)
	}
}

// Files that an earlier start left in the folder of a step aren't part of the one that comes from elsewhere.
func TestAFetchedStepHasOnlyItsOwnFiles(t *testing.T) {
	for _, from := range []int{0, 2} {
		quickCopies(t)
		c := newFakeCluster(2)
		c.fetches = true
		step := int64(10)
		c.resume, c.fetch = &step, []map[string]any{{"machine": 1, "step": 10, "from": from}}
		store := newTestStore(t, 1<<20)
		putAll(t, store, 1, 10, 1, "weights")
		one := c.start(t, 1, `cat $DIR/step-10/part-0 > $DIR/../outputs/seen; ls $DIR/step-10 >> $DIR/../outputs/seen`, func(m *memberRun) {
			put(t, m.cfg.CheckpointDir, "step-10/part-0", "another")
			put(t, m.cfg.CheckpointDir, "step-10/part-9", "another")
			m.cfg.StateDir = t.TempDir()
			if from == 0 {
				m.f.objects["checkpoints/step-10/part-0"], m.f.objects["checkpoints/step-10/DONE"] = []byte("weights"), []byte{}
			}
		})
		two := c.start(t, 2, "true", func(m *memberRun) { m.cfg.Copies = store; put(t, m.cfg.CheckpointDir, "step-10/DONE", "") })
		one.wait(t)
		two.wait(t)
		if got := string(one.f.object("outputs/seen")); got != "weightsDONE\npart-0\n" {
			t.Errorf("from %d: the command saw %q", from, got)
		}
	}
}

// Power can fail soon after a machine kept its steps, and leave a file short that its list says is whole.
func TestAKeptStepThatIsShortDoesntComeBack(t *testing.T) {
	c := newTestStore(t, 10_000)
	job, err := newJailTree(t.TempDir())
	must(t, err)
	defer job.Close()
	dir := filepath.Join(job.base, "checkpoints")
	writeSteps(t, dir, 4)
	c.KeepOwn(2, 7, job, dir)
	must(t, os.Truncate(c.filePath(2, 4, "model"), 0))
	if err := c.GiveBack(2, 4, job, dir); err == nil {
		t.Error("a step with a short file came back")
	}
	if got := finishedSteps(job, dir); len(got) != 0 {
		t.Errorf("the job's folder has the steps %v", got)
	}
	if got := c.held(); len(got) != 0 {
		t.Errorf("Krater would hear of %v", got)
	}
}

// The machine that took a lost one's place has the step from the only copy of it. That one stays while the new machine
// has its part copied again: the new machine can be lost too.
func TestACopyStaysWhenItsStepIsCopiedBack(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	step := int64(10)
	c.resume, c.fetch = &step, []map[string]any{{"machine": 2, "step": 10, "from": 1}}
	c.copies = map[int]map[string]any{2: {"step": 10, "to": 1}}
	c.round = 2
	store := newTestStore(t, 1<<20)
	list := aStep("weights")
	list[0].Time, list[1].Time = 1_700_000_000_123_456_789, 1_700_000_001_000_000_000
	_, _, err := store.Begin(2, 10, 1, list)
	must(t, err)
	must(t, store.Put(2, 10, "part-0", strings.NewReader("weights")))
	must(t, store.Put(2, 10, stepDone, strings.NewReader("")))
	must(t, store.Finish(2, 10))
	store.spare = func() int64 { return 0 } // so that no second one could come in its place
	one := c.start(t, 1, waits, func(m *memberRun) { m.cfg.Copies = store; put(t, m.cfg.CheckpointDir, "step-10/DONE", "") })
	two := c.start(t, 2, waits, nil)
	eventually(t, "the copy is of this round, or gone", func() bool { return store.held()[2][10] != 1 })
	if got := store.held()[2][10]; got != 2 {
		t.Error("the only copy went")
	}
	one.finish(t)
	two.finish(t)
	one.wait(t)
	two.wait(t)
}

// Krater names what must stay with its first answer in a round. A copy that comes in before that must not push out the
// step that the round goes on from.
func TestTheStepThatARoundStartsFromStaysWhenRoomIsMade(t *testing.T) {
	c := newTestStore(t, 400)
	putAll(t, c, 1, 1, 1, strings.Repeat("x", 100))
	from := int64(1)
	c.Rewind(&from)
	if _, _, err := c.Begin(1, 2, 2, aStep(strings.Repeat("x", 300))); err == nil || len(c.held()) != 1 {
		t.Errorf("Begin: %v; the copies are %v", err, c.held())
	}
}

// Machine 1 has only step 10 in storage. Machine 2 took a lost one's place and has step 20 there.
func TestStoredStepsStayUntilEveryMachineHasALaterOne(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	step := int64(20)
	c.resume, c.fetch = &step, []map[string]any{{"machine": 2, "step": 20, "from": 1}}
	store := newTestStore(t, 1<<20)
	putAll(t, store, 2, 20, 1, "weights")
	one := c.start(t, 1, waits, func(m *memberRun) { m.cfg.Copies = store; put(t, m.cfg.CheckpointDir, "step-20/DONE", "") })
	two := c.start(t, 2, waits, func(m *memberRun) {
		m.f.objects["checkpoints/step-10/w"], m.f.objects["checkpoints/step-10/DONE"] = []byte("old"), []byte{}
		m.f.resumed, m.f.syncSeconds = true, 1
	})
	eventually(t, "step 20 is stored", func() bool { return two.f.object("checkpoints/step-20/DONE") != nil })
	time.Sleep(1500 * time.Millisecond) // one more push
	if two.f.object("checkpoints/step-10/DONE") == nil {
		t.Error("the only step that all machines have in storage is gone")
	}
	one.finish(t)
	two.finish(t)
	one.wait(t)
	two.wait(t)
}

// Beside a machine that can't copy, all steps came from storage. In the next round this machine can fetch again, and says
// what is stored: the others may be able to as well by then.
func TestAMachineThatRestoredAllCanFetchInTheNextRound(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(1)
	c.fetches = true
	var said []bool
	f := c.machine(t, 1)
	usual := f.server.Config.Handler
	f.server.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/cluster/join") {
			data, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(data))
			said = append(said, bytes.Contains(data, []byte(`"fetches":true`)))
			if said[len(said)-1] {
				f.writeJSON(w, map[string]any{"state": "restore"})
				return
			}
		}
		usual.ServeHTTP(w, r)
	})
	team := &clusterTeam{api: &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}, box: &linkedSandbox{number: 1, cluster: c},
		info: ClusterInfo{Number: 1, Machines: 1, Fetches: true}, checkpoints: stepSyncer(f, t.TempDir())}
	for range 2 {
		if _, err := team.join(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	if len(said) != 4 || !said[2] {
		t.Errorf("it said that it fetches: %v", said)
	}
}

// What all machines have in storage stays, but it may not keep every newer step out of a full store.
func TestAFullStoreTakesNewerStepsOnceTheyAreSafe(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	one, two := int64(1), int64(2)
	team := &clusterTeam{round: 3, checkpoints: s}
	s.MayGo = team.mayGo
	say := func(stored, safe *int64) {
		team.heard(&Reply{Cluster: &ClusterReply{Round: 3, State: "going", Keep: []int64{}, Stored: stored, Safe: safe}})
	}
	writeSteps(t, s.Dir, 1)
	pushed(t, s)
	dropStep(t, s.Dir, 1)
	writeSteps(t, s.Dir, 2)
	pushed(t, s)
	wantStored(t, f, "step-1/model", "step-1/DONE", "step-2/model", "step-2/DONE") // nobody said that step 1 may go
	say(&one, &two)
	pushed(t, s)
	wantStored(t, f, "step-1/model", "step-1/DONE", "step-2/model", "step-2/DONE")
	writeSteps(t, s.Dir, 3)
	refuseUpload(f, "step-3/model")
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the refused upload isn't reported")
	}
	wantStored(t, f, "step-2/model", "step-2/DONE") // step 2 is on two machines
	refuseUpload(f, "")
	pushed(t, s)

	// After its command ended a machine doesn't speak of steps, and what it heard last still holds. A new round is new.
	team.heard(&Reply{Cluster: &ClusterReply{Round: 3, State: "going"}})
	if team.mayGo(true) != 2 || team.mayGo(false) != 1 {
		t.Errorf("then up to %d and %d may go", team.mayGo(true), team.mayGo(false))
	}
	team.end(true)
	if team.mayGo(true) < 3 || team.mayGo(false) != 1 {
		t.Errorf("once it is over up to %d and %d may go", team.mayGo(true), team.mayGo(false))
	}
}

// fullDisk takes no file.
type fullDisk struct{ tree }

func (fullDisk) Create(path string) (*os.File, error) {
	return nil, &fs.PathError{Op: "create", Path: path, Err: syscall.ENOSPC}
}

// The copy is good. If Krater heard that it can't be had, all machines would go on from an older step.
func TestAMachineWithAFullDiskGivesTheJobBack(t *testing.T) {
	for _, from := range []int{0, 1} {
		quickCopies(t)
		c := newFakeCluster(2)
		c.fetches = true
		step := int64(10)
		c.resume, c.fetch = &step, []map[string]any{{"machine": 2, "step": 10, "from": from}}
		store := newTestStore(t, 1<<20)
		putAll(t, store, 2, 10, 1, "weights")
		one := c.start(t, 1, "true", func(m *memberRun) { m.cfg.Copies = store; put(t, m.cfg.CheckpointDir, "step-10/DONE", "") })
		two := c.start(t, 2, "true", func(m *memberRun) {
			m.cfg.Files = fullDisk{m.cfg.Files}
			m.f.objects["checkpoints/step-10/w"], m.f.objects["checkpoints/step-10/DONE"] = []byte("w"), []byte{}
		})
		two.wait(t)
		if !errors.Is(two.err, errInterrupted) || len(two.f.exitCodes) != 0 {
			t.Errorf("from %d: it ended with %v, and told Krater %v", from, two.err, two.f.exitCodes)
		}
		c.mu.Lock()
		if len(c.failed) != 1 || c.failed[0]["full"] != true {
			t.Errorf("from %d: Krater heard %v", from, c.failed)
		}
		c.mu.Unlock()
		one.stop <- StopRequest{Why: "enough", Interrupted: true}
		one.box.Abort()
		one.wait(t)
	}
}

// The first look at Krater's orders in a round comes before its first answer.
func TestCopiesStayUntilKraterSaysWhichMayGo(t *testing.T) {
	c := newTestStore(t, 400)
	putAll(t, c, 1, 1, 1, strings.Repeat("x", 100))
	from := int64(1)
	c.Rewind(&from)
	team := &clusterTeam{round: 2, info: ClusterInfo{Number: 1}, copies: c, checkpoints: &Syncer{Dir: t.TempDir()}}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	team.copySteps(ctx, nil, 2, 0, time.Millisecond, time.Millisecond)
	if _, _, err := c.Begin(1, 2, 2, aStep(strings.Repeat("x", 300))); !errors.Is(err, errNoCopyRoom) || len(c.held()) != 1 {
		t.Errorf("Begin: %v; the copies are %v", err, c.held())
	}
}
