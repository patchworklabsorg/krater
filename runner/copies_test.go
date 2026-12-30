package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"
)

func newTestStore(t *testing.T, most int64) *copyStore {
	t.Helper()
	c, err := newCopyStore(t.TempDir(), most, func() int64 { return 1 << 40 })
	must(t, err)
	t.Cleanup(func() { c.files.Close() })
	return c
}

func aStep(files ...string) (list []copiedFile) {
	for _, content := range append(files, "") {
		list = append(list, copiedFile{Name: fmt.Sprintf("part-%d", len(list)), Size: int64(len(content)), Time: 1})
	}
	list[len(list)-1].Name = stepDone
	return list
}

func putAll(t *testing.T, c *copyStore, number int, step int64, round int, files ...string) {
	t.Helper()
	list := aStep(files...)
	if _, done, err := c.Begin(number, step, round, list); err != nil || done {
		t.Fatalf("Begin: %v, %v", done, err)
	}
	for i, f := range list {
		must(t, c.Put(number, step, f.Name, strings.NewReader(append(files, "")[i])))
	}
	must(t, c.Finish(number, step))
}

func TestACopyCountsOnlyWhenAllOfItIsThere(t *testing.T) {
	c := newTestStore(t, 1000)
	list := aStep("weights", "more")
	if _, _, err := c.Begin(3, 10, 2, list); err != nil {
		t.Fatal(err)
	}
	must(t, c.Put(3, 10, "part-0", strings.NewReader("weights")))
	if err := c.Put(3, 10, "part-1", strings.NewReader("mor")); err == nil {
		t.Error("a file that is too short was taken")
	}
	if err := c.Put(3, 10, "part-1", strings.NewReader("more than that")); err == nil {
		t.Error("a file that is too long was taken")
	}
	if err := c.Put(3, 10, "other", strings.NewReader("x")); err == nil {
		t.Error("a file that nobody spoke of was taken")
	}
	if err := c.Finish(3, 10); err == nil || len(c.held()) != 0 {
		t.Errorf("half a copy counts: %v, %v", err, c.held())
	}
	if _, err := c.Open(3, 10, "part-0"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("half a copy can be read: %v", err)
	}
	// The other machine comes back, also after this runner started again: what is here needn't come twice.
	c.coming = map[int]*comingCopies{}
	have, done, err := c.Begin(3, 10, 2, list)
	if err != nil || done || !slices.Equal(have, []string{"part-0"}) {
		t.Fatalf("again: %v, %v, %v", have, done, err)
	}
	must(t, c.Put(3, 10, "part-1", strings.NewReader("more")))
	must(t, c.Put(3, 10, stepDone, strings.NewReader("")))
	must(t, c.Finish(3, 10))
	if got := c.held(); !reflect.DeepEqual(got, map[int]map[int64]int{3: {10: 2}}) {
		t.Errorf("held = %v", got)
	}
	// The same step in a later round is the same copy; one that was written again is another.
	if _, done, err := c.Begin(3, 10, 5, list); !done || err != nil || c.held()[3][10] != 5 {
		t.Errorf("the same again: %v, %v, %v", done, err, c.held())
	}
	list[0].Time = 9
	if have, done, err := c.Begin(3, 10, 6, list); done || err != nil || len(have) != 0 || len(c.held()) != 0 {
		t.Errorf("a changed one: %v, %v, %v, %v", have, done, err, c.held())
	}
}

func TestACopyStaysInItsFolder(t *testing.T) {
	c := newTestStore(t, 1000)
	for _, name := range []string{"../x", "/etc/x", "a/../../x", "", ".", "a//b", "x.krater-partial"} {
		if _, _, err := c.Begin(1, 1, 1, []copiedFile{{Name: name}, {Name: stepDone}}); err == nil {
			t.Errorf("%q was taken", name)
		}
	}
	for name, list := range map[string][]copiedFile{
		"no DONE":        {{Name: "a"}},
		"a name twice":   {{Name: "a"}, {Name: "a"}, {Name: stepDone}},
		"less than zero": {{Name: "a", Size: -1}, {Name: stepDone}},
		"too much":       {{Name: "a", Size: 1 << 62}, {Name: "b", Size: 1 << 62}, {Name: stepDone}},
	} {
		if _, _, err := c.Begin(1, 1, 1, list); err == nil {
			t.Errorf("%s was taken", name)
		}
	}
	putAll(t, c, 1, 1, 1, "x")
	secret := filepath.Join(t.TempDir(), "secret")
	must(t, os.WriteFile(secret, []byte("s"), 0o600))
	must(t, os.Remove(c.filePath(1, 1, "part-0")))
	must(t, os.Symlink(secret, c.filePath(1, 1, "part-0")))
	for _, name := range []string{"part-0", "../../../secret", "/etc/hostname"} {
		if f, err := c.Open(1, 1, name); err == nil {
			f.Close()
			t.Errorf("%q leads out", name)
		}
	}
}

func TestCopiesMakeRoomAndGo(t *testing.T) {
	c := newTestStore(t, 400) // the lists count too
	big := strings.Repeat("x", 100)
	putAll(t, c, 1, 1, 1, big)
	putAll(t, c, 2, 1, 1, "small")
	c.Keep([]int64{1})
	if _, _, err := c.Begin(1, 2, 1, aStep(strings.Repeat("x", 380))); !errors.Is(err, errNoCopyRoom) {
		t.Errorf("more than it may hold: %v", err)
	}
	if len(c.held()) != 2 {
		t.Errorf("what must stay went: %v", c.held())
	}
	c.Keep([]int64{2}) // one step isn't enough to let the older ones go
	if len(c.held()) != 2 {
		t.Errorf("held = %v", c.held())
	}
	if _, _, err := c.Begin(1, 2, 1, aStep(strings.Repeat("x", 250))); err != nil || len(c.held()) != 0 {
		t.Errorf("no room was made: %v, %v", err, c.held())
	}
	c = newTestStore(t, 5000)
	for _, step := range []int64{1, 2, 3, 4} {
		putAll(t, c, 1, step, 1, "x")
	}
	c.Keep([]int64{3, 2})
	if got := c.held()[1]; len(got) != 3 || got[1] != 0 {
		t.Errorf("kept %v", got)
	}
	from := int64(3)
	c.Rewind(&from)
	if got := c.held()[1]; len(got) != 2 || got[4] != 0 {
		t.Errorf("after the rewind %v", got)
	}
	c.Rewind(nil)
	if got := c.held(); len(got) != 0 {
		t.Errorf("from the beginning %v", got)
	}
	c.spare = func() int64 { return 5 }
	if _, _, err := c.Begin(1, 1, 1, aStep("123456")); !errors.Is(err, errNoCopyRoom) {
		t.Errorf("the disk is full: %v", err)
	}
}

func TestAMachineKeepsItsOwnStepsAndGetsThemBack(t *testing.T) {
	c := newTestStore(t, 10_000)
	job, err := newJailTree(t.TempDir())
	must(t, err)
	defer job.Close()
	dir := filepath.Join(job.base, "checkpoints")
	write := func(name, content string) {
		path := filepath.Join(dir, filepath.FromSlash(name))
		must(t, os.MkdirAll(filepath.Dir(path), 0o755))
		must(t, os.WriteFile(path, []byte(content), 0o644))
	}
	for n := 1; n <= 5; n++ {
		write(fmt.Sprintf("step-%d/deep/part", n), fmt.Sprint("part ", n))
		if n < 5 {
			write(fmt.Sprintf("step-%d/DONE", n), "")
		}
	}
	must(t, os.Chmod(filepath.Join(dir, "step-4"), 0o500)) // as a job may leave it
	c.KeepOwn(2, 7, job, dir)
	if got := c.held(); !reflect.DeepEqual(got, map[int]map[int64]int{2: {2: 7, 3: 7, 4: 7}}) {
		t.Fatalf("kept %v", got)
	}
	write("step-4/half", "from another start")
	must(t, c.GiveBack(2, 4, job, dir))
	if data, err := os.ReadFile(filepath.Join(dir, "step-4", "deep", "part")); err != nil || string(data) != "part 4" {
		t.Errorf("%q, %v", data, err)
	}
	if _, err := os.Stat(filepath.Join(dir, "step-4", "half")); err == nil {
		t.Error("files of two saves are mixed")
	}
	if got := c.held()[2]; len(got) != 2 {
		t.Errorf("then it has %v", got)
	}
	// A job can put a link in place of its folder.
	outside := t.TempDir()
	must(t, os.MkdirAll(filepath.Join(outside, "step-9"), 0o755))
	must(t, os.WriteFile(filepath.Join(outside, "step-9", stepDone), nil, 0o644))
	must(t, os.RemoveAll(dir))
	must(t, os.Symlink(outside, dir))
	c.KeepOwn(2, 8, job, dir)
	if _, err := os.Stat(filepath.Join(outside, "step-9", stepDone)); err != nil || len(c.held()[2]) != 2 {
		t.Errorf("a link was followed: %v, %v", err, c.held())
	}
	if err := c.GiveBack(2, 3, job, dir); err == nil {
		t.Error("a step was put outside")
	}
	if _, err := os.Stat(filepath.Join(outside, "step-3")); err == nil {
		t.Error("a step is outside")
	}
}

func quickCopies(t *testing.T) {
	quickRounds(t)
	look, again, ready := copyLook, copyAgain, readyPause
	copyLook, copyAgain, readyPause = 20*time.Millisecond, 100*time.Millisecond, 20*time.Millisecond
	t.Cleanup(func() { copyLook, copyAgain, readyPause = look, again, ready })
}

func (m *memberRun) has(name string) string {
	data, err := os.ReadFile(filepath.Join(m.cfg.CheckpointDir, filepath.FromSlash(name)))
	if err != nil {
		return "nothing"
	}
	return string(data)
}

const (
	saves = `mkdir -p $DIR/step-10/deep; echo "weights of $KRATER_MACHINE" > $DIR/step-10/deep/w; touch $DIR/step-10/DONE; `
	waits = `until [ -e $DIR/../go ]; do sleep 0.05; done; `
	reads = `cat $DIR/step-10/deep/w > $DIR/../outputs/seen; ls $DIR >> $DIR/../outputs/seen`
)

func (m *memberRun) finish(t *testing.T) {
	t.Helper()
	must(t, os.WriteFile(filepath.Join(filepath.Dir(m.cfg.CheckpointDir), "go"), nil, 0o644))
}

func TestAStepIsCopiedAndComesBackFromTheOtherMachine(t *testing.T) {
	quickCopies(t)
	// The machines of a test share the process's log, and one that ends can take it from the others: this sees every line.
	var said bytes.Buffer
	log.SetOutput(&said)
	defer log.SetOutput(os.Stderr)
	c := newFakeCluster(2)
	c.fetches = true
	stores := []*copyStore{newTestStore(t, 1<<20), newTestStore(t, 1<<20)}
	with := func(i int) func(*memberRun) { return func(m *memberRun) { m.cfg.Copies = stores[i] } }
	one, two := c.start(t, 1, saves+waits, with(0)), c.start(t, 2, saves+waits, with(1))
	eventually(t, "Krater hears of the step", func() bool {
		c.mu.Lock()
		defer c.mu.Unlock()
		beats := c.beats[1]
		return len(beats) > 0 && fmt.Sprint(beats[len(beats)-1]["steps"]) == "[10]"
	})
	c.mu.Lock()
	c.copies = map[int]map[string]any{1: {"step": 10, "to": 2}, 2: {"step": 10, "to": 1}}
	c.mu.Unlock()
	eventually(t, "both steps are copied", func() bool { return stores[1].held()[1][10] == 1 && stores[0].held()[2][10] == 1 })

	// Machine 2 is lost, and another one takes its place: it has nothing, and storage neither.
	two.stop <- StopRequest{Why: "lost", Interrupted: true}
	two.wait(t)
	c.nextRound(10)
	c.mu.Lock()
	c.fetch, c.copies = []map[string]any{{"machine": 2, "step": 10, "from": 1}}, nil
	c.mu.Unlock()
	stores[1] = newTestStore(t, 1<<20)
	three := c.start(t, 2, reads, with(1))
	eventually(t, "the first machine starts again", func() bool { return one.box.starts() == 2 })
	one.finish(t)
	one.wait(t)
	three.wait(t)
	if got := string(three.f.object("outputs/seen")); got != "weights of 2\nstep-10\n" {
		t.Errorf("the new machine saw %q; its log:\n%s", got, three.f.object("logs/attempt-1.log"))
	}
	log.SetOutput(os.Stderr)
	if !strings.Contains(said.String(), "waiting until machine 2 has its checkpoint of step 10") {
		t.Errorf("the other machine didn't wait:\n%s", said.String())
	}
	// A machine that was stopped keeps its own; one whose cluster is over doesn't.
	if stores[0].held()[1] != nil {
		t.Errorf("machine 1 kept %v after the end", stores[0].held())
	}
}

func TestAStoppedMachineGoesOnFromWhatItKept(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	stores := []*copyStore{newTestStore(t, 1<<20), newTestStore(t, 1<<20)}
	with := func(i int) func(*memberRun) { return func(m *memberRun) { m.cfg.Copies = stores[i] } }
	members := []*memberRun{c.start(t, 1, saves+waits, with(0)), c.start(t, 2, saves+waits, with(1))}
	for i, m := range members {
		eventually(t, "it saved", func() bool { return m.has("step-10/DONE") == "" })
		m.stop <- StopRequest{Why: "the window closes", Interrupted: true}
		m.wait(t)
		if stores[i].held()[i+1][10] != 1 {
			t.Fatalf("machine %d kept %v", i+1, stores[i].held())
		}
	}
	c.nextRound(10)
	c.fetch = []map[string]any{{"machine": 1, "step": 10, "from": 1}, {"machine": 2, "step": 10, "from": 2}}
	members = []*memberRun{c.start(t, 1, reads, with(0)), c.start(t, 2, reads, with(1))}
	for i, m := range members {
		m.wait(t)
		if got := string(m.f.object("outputs/seen")); got != fmt.Sprintf("weights of %d\nstep-10\n", i+1) {
			t.Errorf("machine %d saw %q", i+1, got)
		}
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.failed) != 0 {
		t.Errorf("failed: %v", c.failed)
	}
}

func TestACopyThatCantBeHadBeginsAnotherRound(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	step := int64(10)
	c.resume, c.fetch = &step, []map[string]any{{"machine": 2, "step": 10, "from": 1}}
	one, two := c.start(t, 1, "true", nil), c.start(t, 2, "true", nil) // machine 1 keeps no copies
	one.wait(t)
	two.wait(t)
	if len(c.failed) != 1 || c.failed[0]["from"] != float64(1) || c.failed[0]["step"] != float64(10) || c.failed[0]["round"] != float64(1) {
		t.Errorf("Krater heard %v", c.failed)
	}
	if one.box.starts() != 1 || two.box.starts() != 1 || one.err != nil || two.err != nil {
		t.Errorf("starts: %d, %d; %v, %v", one.box.starts(), two.box.starts(), one.err, two.err)
	}
}

func TestAStopEndsTheWaitForACopy(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	c.fetch = []map[string]any{{"machine": 2, "step": 10, "from": 1}}
	// Machine 2 doesn't get its links up, so machine 1 waits for it.
	one := c.start(t, 1, "true", nil)
	two := c.start(t, 2, "true", func(m *memberRun) { m.box.refuse = slices.Repeat([]error{errPeers{[]int{1}}}, 1000) })
	eventually(t, "machine 1 waits", func() bool {
		one.box.mu.Lock()
		defer one.box.mu.Unlock()
		return one.box.network != nil
	})
	began := time.Now()
	one.box.Abort()
	one.stop <- StopRequest{Why: "needed", Interrupted: true}
	two.stop <- StopRequest{Why: "needed", Interrupted: true}
	one.wait(t)
	two.wait(t)
	if took := time.Since(began); took > 5*time.Second || one.box.starts() != 0 {
		t.Errorf("it took %s, and the command started %d times", took, one.box.starts())
	}
	// And so does another round.
	c = newFakeCluster(2)
	c.fetches = true
	c.fetch = []map[string]any{{"machine": 2, "step": 10, "from": 1}}
	one = c.start(t, 1, "true", nil)
	two = c.start(t, 2, "true", func(m *memberRun) { m.box.refuse = slices.Repeat([]error{errPeers{[]int{1}}}, 3) })
	eventually(t, "machine 1 waits", func() bool {
		one.box.mu.Lock()
		defer one.box.mu.Unlock()
		return one.box.network != nil
	})
	c.mu.Lock()
	c.fetch = nil
	c.mu.Unlock()
	c.nextRound(0)
	one.wait(t)
	two.wait(t)
	if one.box.starts() != 1 || one.err != nil {
		t.Errorf("%d starts, %v", one.box.starts(), one.err)
	}
}

func TestStoredStepsStayInStorageUntilTheyAreNeeded(t *testing.T) {
	quickCopies(t)
	c := newFakeCluster(2)
	c.fetches = true
	step := int64(20)
	c.resume, c.fetch, c.stored = &step, []map[string]any{{"machine": 1, "step": 20, "from": 0}}, &step
	stored := func(m *memberRun) {
		m.f.objects = map[string][]byte{"checkpoints/step-10/w": []byte("old"), "checkpoints/step-10/DONE": {},
			"checkpoints/step-20/w": []byte("new"), "checkpoints/step-20/DONE": {}, "checkpoints/notes": []byte("n")}
		m.f.resumed = true
	}
	one := c.start(t, 1, `ls $DIR > $DIR/../outputs/seen; mkdir $DIR/step-30; echo 30 > $DIR/step-30/w; touch $DIR/step-30/DONE; rm -r $DIR/step-20; sleep 2`, stored)
	two := c.start(t, 2, "true", nil)
	one.wait(t)
	two.wait(t)
	if got := string(one.f.object("outputs/seen")); got != "notes\nstep-20\n" {
		t.Errorf("before the command there was %q", got)
	}
	if got := fmt.Sprint(c.joined[1]["stored"], c.joined[1]["steps"]); got != "[10 20] []" {
		t.Errorf("Krater heard %s", got)
	}
	// Steps that this machine never had here leave storage as well, once a newer one is there. Step 20 stays: it is the
	// newest that every machine has there.
	one.f.mu.Lock()
	defer one.f.mu.Unlock()
	for name := range one.f.objects {
		if strings.Contains(name, "step-10") {
			t.Errorf("%s is still stored", name)
		}
	}
	if _, ok := one.f.objects["checkpoints/step-20/DONE"]; !ok {
		t.Error("no step is left that all machines have in storage")
	}
	if _, ok := one.f.objects["checkpoints/step-30/DONE"]; !ok {
		t.Error("the new step isn't stored")
	}
}

func TestAFullStoreDoesntStayOnAnOldStepForEver(t *testing.T) {
	f := newFakeKrater(t)
	job, err := newJailTree(t.TempDir())
	must(t, err)
	defer job.Close()
	s := NewSyncer(&API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}, "checkpoints", job.base, http.DefaultClient)
	s.Steps, s.Files = true, job
	save := func(step int) {
		dir := filepath.Join(job.base, stepName(int64(step)))
		must(t, os.MkdirAll(dir, 0o755))
		must(t, os.WriteFile(filepath.Join(dir, "w"), []byte("weights"), 0o644))
		must(t, os.WriteFile(filepath.Join(dir, stepDone), nil, 0o644))
	}
	stored := func() []int64 { return s.storedSteps(9) }
	save(1)
	save(2)
	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}
	// The job keeps two steps, and so many fit: the third has room once the first is gone.
	save(3)
	must(t, os.RemoveAll(filepath.Join(job.base, "step-1")))
	f.refuse = "step-3/w"
	if _, err := s.Push(context.Background()); err == nil {
		t.Fatal("the full store took it")
	}
	if got := stored(); !slices.Equal(got, []int64{2}) {
		t.Fatalf("stored are %v", got)
	}
	f.refuse = ""
	if _, err := s.Push(context.Background()); err != nil || !slices.Equal(stored(), []int64{2, 3}) {
		t.Errorf("stored are %v, %v", stored(), err)
	}
}
