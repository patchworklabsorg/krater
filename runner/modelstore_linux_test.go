package main

import (
	"context"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func newStore(t *testing.T, folder string) (*fileKeep, string) {
	t.Helper()
	view := t.TempDir()
	store, err := openStore(folder, view, 1<<40, func() int64 { return 1 << 40 })
	must(t, err)
	return store.(*fileKeep), view
}

// jobOf gets the site's file for a job of its own, as sifJob does, and returns the job's store and folder of links.
func (s *aSite) jobOf(t *testing.T, folder string) (*fileKeep, string, *loader) {
	t.Helper()
	store, view := newStore(t, folder)
	l := s.loader(s.machine[0], projectID(1), nobody)
	l.keep = store
	data := filepath.Join(t.TempDir(), "data")
	must(t, os.MkdirAll(filepath.Join(data, "model"), 0o755))
	files, err := newJailTree(data)
	must(t, err)
	t.Cleanup(func() { files.Close() })
	l.files = files
	f := s.file
	f.Path = filepath.Join(data, "model", "model.bin")
	must(t, l.allFromStorage(context.Background(), []largeFile{f}))
	if to, err := os.Readlink(f.Path); err != nil || to != "/.krater/models/"+f.ID {
		t.Errorf("the job's model is a link to %q, %v", to, err)
	}
	return store, view, l
}

func TestAMachineKeepsAPublicModelOnceForAllJobs(t *testing.T) {
	s, folder := newSite(t, 1, 1<<20, 64<<10, 0), t.TempDir()
	secret := strings.Repeat("ab", 32) // of another project's job
	first, view1, _ := s.jobOf(t, folder)
	must(t, os.WriteFile(filepath.Join(folder, keepFolder, "files", secret), []byte("another model"), 0o444))
	second, view2, l := s.jobOf(t, folder)
	if s.stored.Load() != 1<<20 || l.stats.kept.Load() != 1<<20 {
		t.Errorf("%d bytes left the store, %d were here", s.stored.Load(), l.stats.kept.Load())
	}
	one, err1 := os.Stat(filepath.Join(view1, s.file.ID))
	two, err2 := os.Stat(filepath.Join(view2, s.file.ID))
	if errors.Join(err1, err2) != nil || !os.SameFile(one, two) || one.Mode().Perm() != 0o444 {
		t.Errorf("not one read-only file for both: %v, %v", err1, err2)
	}
	if names, _ := os.ReadDir(view2); len(names) != 1 {
		t.Errorf("the job sees %v", names)
	}

	all := func(string, time.Duration) bool { return true }
	agent, _ := newStore(t, folder)
	defer agent.Close()
	left := func() int {
		n, err := agent.Forget(all)
		must(t, err)
		return n
	}
	if n := left(); n != 1 { // the secret one: the others are in use
		t.Errorf("%d files went", n)
	}
	first.Close()
	if idle, _ := agent.Idle(); len(idle) != 0 || left() != 0 {
		t.Errorf("idle while the second job has it: %v", idle)
	}
	second.Close()
	if idle, _ := agent.Idle(); len(idle) != 0 || left() != 0 {
		t.Errorf("idle while the jobs' folders are here: %v", idle)
	}
	must(t, errors.Join(os.RemoveAll(view1), os.RemoveAll(view2)))
	if idle, _ := agent.Idle(); idle[s.file.ID] == 0 {
		t.Errorf("not idle after the last job: %v", idle)
	}
	if n, _ := agent.Forget(func(_ string, unused time.Duration) bool { return unused > time.Hour }); n != 0 {
		t.Error("the time without a job doesn't run from the end of the last one")
	}
	if left() != 1 {
		t.Error("it can't be removed")
	}
}

func TestARunnerTakesTheFilesThatItsJobWasLent(t *testing.T) {
	s, folder := newSite(t, 1, 1<<20, 64<<10, 0), t.TempDir()
	s.jobOf(t, folder)
	agent, view := newStore(t, folder)
	defer agent.Close()
	if size := agent.Lend([]string{s.file.ID}, view); size < 1<<20 {
		t.Fatalf("lent %d bytes", size)
	}
	before := s.stored.Load()
	runner, err := openStore(folder, view, 1<<40, func() int64 { return 0 }) // no room for a second one
	must(t, err)
	defer runner.Close()
	l := s.loader(s.machine[0], projectID(2), nobody)
	l.keep = runner
	data := filepath.Join(t.TempDir(), "data")
	must(t, os.MkdirAll(filepath.Join(data, "model"), 0o755))
	files, err := newJailTree(data)
	must(t, err)
	defer files.Close()
	l.files = files
	f := s.file
	f.Path = filepath.Join(data, "model", "model.bin")
	must(t, l.allFromStorage(context.Background(), []largeFile{f}))
	if to, _ := os.Readlink(f.Path); to != "/.krater/models/"+f.ID || s.stored.Load() != before {
		t.Errorf("a link to %q, and %d bytes came again", to, s.stored.Load()-before)
	}
	if names, _ := os.ReadDir(view); len(names) != 1 {
		t.Errorf("the job sees %v", names)
	}
}

func TestOnlyPublicModelsGoToTheStore(t *testing.T) {
	quickFiles(t)
	for _, public := range []bool{true, false} {
		f := newFakeKrater(t)
		f.tinyModel(2)
		f.public, f.command = public, "true"
		cfg := f.cfg(t)
		own, folder := t.TempDir(), t.TempDir()
		store, _ := newStore(t, folder)
		cfg.Keep, cfg.Models = newKeep(t, own, 1<<40), store
		if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
			t.Fatalf("Run = %d, %v", code, err)
		}
		store.Close()
		count := func(folder string) int {
			names, err := os.ReadDir(filepath.Join(folder, keptFiles))
			must(t, err)
			return len(names)
		}
		if inStore, inOwn := count(folder), count(own); (inStore == 2) != public || (inOwn == 2) == public || inStore+inOwn != 2 {
			t.Errorf("public %v: %d files in the store, %d in the project's folder", public, inStore, inOwn)
		}
	}
}

// storeAgent is an agent with shared folders and a model in its store that no job uses.
func storeAgent(t *testing.T, h *fakeHost) (*pollKrater, *Agent, string, string) {
	t.Helper()
	quickShare(t)
	k := newPollKrater(t)
	c, err := parseAgentConfig([]byte(goodAgentConfig))
	must(t, err)
	c.KraterURL, c.SharedGB = k.URL, 3
	h.gpus, h.started = []GPU{gpu(1, "A")}, map[string]*fakeProcess{}
	h.addresses = []localAddress{{Address: "127.0.0.1", Prefix: 8}}
	if h.free == 0 {
		h.free = 1020 << 30
	}
	a := againAgent(t, k, h, c, t.TempDir())
	id := hexSum([]byte("weights"))
	path := filepath.Join(a.State, "models", keptFiles, id)
	must(t, os.WriteFile(path, []byte("weights"), 0o444))
	return k, a, id, path
}

func TestAnAgentRemovesTheCopiesThatKraterNames(t *testing.T) {
	k, a, id, path := storeAgent(t, &fakeHost{})
	port := newSite(t, 1, 10, 10, 0).machine[0]
	port.share.follow(port.name, nil, nil)
	k.set(func() { k.answer.Share = &shareOrder{port.port} })
	a.pollAll()
	a.pollAll()
	if r := k.last().Share; r == nil || !slices.Equal(r.Idle, []string{id}) || !slices.Equal(r.Files, []string{id}) {
		t.Fatalf("it says %+v", r)
	}
	k.set(func() { k.answer.ForgetFiles = []string{hexSum(nil)} })
	a.pollAll()
	if _, err := os.Stat(path); err != nil {
		t.Error("another file went")
	}
	job, _ := newStore(t, a.modelsAt)
	must(t, job.Use([]string{id}))
	k.set(func() { k.answer.ForgetFiles = []string{id} })
	a.pollAll()
	if _, err := os.Stat(path); err != nil {
		t.Error("it went while a job used it")
	}
	job.Close()
	a.pollAll()
	if _, err := os.Stat(path); err == nil {
		t.Error("it is still here")
	}
}

func TestModelsThatNoJobUsesMakeWayAndGrowOld(t *testing.T) {
	_, a, _, path := storeAgent(t, &fakeHost{})
	a.clean()
	if _, err := os.Stat(path); err != nil {
		t.Error("a new one went")
	}
	a.relieveModels(func() bool { return true })
	if _, err := os.Stat(path); err != nil {
		t.Error("it went with enough room")
	}
	old := time.Now().Add(-15 * 24 * time.Hour)
	must(t, os.Chtimes(path, old, old))
	a.clean()
	if _, err := os.Stat(path); err == nil {
		t.Error("one that no job used for 15 days is still here")
	}

	h := &fakeHost{}
	_, a, _, path = storeAgent(t, h)
	h.set(func() { h.free = 1 << 30 }) // under the reserve
	if err := a.images.makeRoom("", 0); !errors.Is(err, errNoRoom) {
		t.Errorf("room for a job: %v", err)
	}
	if _, err := os.Stat(path); err == nil {
		t.Error("it stayed, though a job needed the room")
	}
}

func TestAPublicModelInAdvanceGoesToTheStore(t *testing.T) {
	k, a, _, _ := storeAgent(t, &fakeHost{})
	model, large, _ := storedModel(t, k)
	model.Public = true
	k.set(func() { k.answer.PrefetchModel = model })
	a.pollAll()
	until(t, "the model is here", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return len(a.ahead.models) == 1 })
	if data, err := os.ReadFile(filepath.Join(a.State, "models", keptFiles, hexSum([]byte(large)))); err != nil || string(data) != large {
		t.Errorf("kept %d bytes, %v", len(data), err)
	}
	if spec := a.spec([]GPUDevice{{UUID: "GPU-1"}}, 1, nil); spec.Models != a.modelsAt || spec.Limits.ModelsBytes != 12<<30 {
		t.Errorf("the job gets the store %q with %d bytes", spec.Models, spec.Limits.ModelsBytes)
	}
}

func TestPartsThatNobodyBringsMakeWayToo(t *testing.T) {
	_, a, id, whole := storeAgent(t, &fakeHost{})
	files := filepath.Dir(whole)
	left, comes := filepath.Join(files, hexSum([]byte("left"))+".part"), filepath.Join(files, hexSum([]byte("comes"))+".part")
	must(t, errors.Join(os.WriteFile(left, make([]byte, 100_000), 0o644), os.WriteFile(comes, make([]byte, 100_000), 0o644)))
	writer, err := os.OpenFile(comes, os.O_RDWR, 0)
	must(t, err)
	defer writer.Close()
	must(t, lock(writer))
	if got := a.idleModels(); !slices.Equal(got, []string{id}) {
		t.Errorf("Krater hears of %v", got)
	}
	if got := a.idleBytes(); got < 100_000 || got > 150_000 {
		t.Errorf("%d bytes can make way", got)
	}
	old := time.Now().Add(-15 * 24 * time.Hour)
	must(t, errors.Join(os.Chtimes(left, old, old), os.Chtimes(comes, old, old)))
	a.clean()
	there := func(path string) bool { _, err := os.Stat(path); return err == nil }
	if there(left) || !there(comes) || !there(whole) {
		t.Errorf("after 15 days: left over %v, coming %v, new %v", there(left), there(comes), there(whole))
	}
	must(t, os.WriteFile(left, make([]byte, 100_000), 0o644))
	a.relieveModels(func() bool { return false })
	if there(left) || !there(comes) || there(whole) {
		t.Errorf("when a job needs room: left over %v, coming %v, idle %v", there(left), there(comes), there(whole))
	}
}

// Krater gave the job the room that its model takes up as part of its own disk. So the model stays, and its room isn't
// asked for twice.
func TestAJobsOwnModelDoesntMakeWayForIt(t *testing.T) {
	k, a, id, path := storeAgent(t, &fakeHost{used: map[string]int64{"models": 4 << 30}})
	h := a.Host.(*fakeHost)
	other := filepath.Join(filepath.Dir(path), hexSum([]byte("other")))
	must(t, os.WriteFile(other, []byte("other"), 0o444))
	job := k.job(job1, 0)
	job.Models = []string{id, hexSum(nil), "../../x"}
	running(t, a, k, h, job)
	view := filepath.Join(a.State, "jobs", job1, "models")
	if names, err := os.ReadDir(view); err != nil || len(names) != 1 || names[0].Name() != id {
		t.Errorf("the job has %v, %v", names, err)
	}
	a.relieveModels(func() bool { return false })
	there := func(path string) bool { _, err := os.Stat(path); return err == nil }
	if !there(path) || there(other) {
		t.Errorf("when room is needed its model stays: %v, another one: %v", there(path), there(other))
	}
	if got := a.keepFree() >> 30; got != 20+10-4+3 { // the reserve, its disk without the model, the shared folder
		t.Errorf("%d GB must stay free", got)
	}
	before, err := a.spare()
	must(t, err)
	a.mu.Lock()
	a.jobs[job1].lent = 4 << 30
	a.mu.Unlock()
	if after, _ := a.spare(); after-before < 4<<30-1<<20 || after-before > 4<<30 {
		t.Errorf("the model in use gives %d MB back to the count", (after-before)>>20)
	}
}
