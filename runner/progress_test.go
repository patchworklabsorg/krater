package main

import (
	"context"
	"encoding/json"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func setForTest[T any](t *testing.T, v *T, to T) {
	old := *v
	*v = to
	t.Cleanup(func() { *v = old })
}

// Production, 2026-12-12: a box was stopped four times halfway through the same save, and each time the next one
// restored the save before it and sent everything again. A long save now stores the manifest as it goes, so a box
// resumed after the stop sends only what the stopped save hadn't.
func TestASaveStoppedHalfwayKeepsWhatItSent(t *testing.T) {
	setForTest(t, &progressEvery, 0)
	setForTest(t, &transferWorkers, 1) // one file at a time, in order
	f := newFakeKrater(t)
	dir := t.TempDir()
	names := []string{"a.txt", "b.txt", "c.txt", "d.txt", "e.txt", "f.txt", "g.txt", "h.txt"}
	old := time.Now().Add(-time.Hour)
	for _, n := range names {
		write(t, filepath.Join(dir, n), "v1", 0o644)
		os.Chtimes(filepath.Join(dir, n), old, old)
	}
	ctx := context.Background()
	s := workspaceSyncer(f, dir)
	if _, err := s.Restore(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Push(ctx); err != nil {
		t.Fatal(err)
	}

	for _, n := range names {
		write(t, filepath.Join(dir, n), "version two", 0o644)
	}
	write(t, filepath.Join(dir, "new.txt"), "brand new", 0o644)
	stop, cancel := context.WithCancel(ctx)
	defer cancel()
	sentFiles := 0
	f.onPut = func(key string) {
		if key == "workspace/"+manifestName {
			// Every manifest names only what storage holds: a changed file by its new size once it is stored.
			var m workspaceManifest
			if err := json.Unmarshal(f.objects[key], &m); err != nil {
				t.Errorf("manifest: %v", err)
				return
			}
			for _, e := range m.Entries {
				if got := f.objects["workspace/"+e.Stored]; e.Type == "file" && int64(len(got)) != e.Size {
					t.Errorf("the manifest names %s at %d bytes while storage holds %q", e.Path, e.Size, got)
				}
			}
			return
		}
		if sentFiles++; sentFiles == 4 {
			cancel() // the box is stopped while the fourth file goes up
		}
	}
	if _, err := s.Push(stop); err == nil {
		t.Fatal("the stopped save succeeded")
	}

	f.mu.Lock()
	kept := 0
	for _, e := range storedManifest(t, f).Entries {
		if e.Size == int64(len("version two")) {
			kept++
		}
	}
	sentFiles = 0
	f.onPut = func(key string) {
		if key != "workspace/"+manifestName {
			sentFiles++
		}
	}
	f.mu.Unlock()
	if kept < 3 {
		t.Fatalf("the stored manifest names %d of the files the stopped save sent, want at least 3", kept)
	}

	// The box resumes on the same machine: a new runner, the same disk.
	resumed := workspaceSyncer(f, dir)
	if _, err := resumed.Restore(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := resumed.Push(ctx); err != nil {
		t.Fatal(err)
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if want := len(names) + 1 - kept; sentFiles != want {
		t.Errorf("the resumed box sent %d files, want %d: the %d the stopped save had stored go up again", sentFiles,
			want, kept)
	}
	for _, n := range names {
		if got := string(f.objects["workspace/"+n]); got != "version two" {
			t.Errorf("%s stored as %q", n, got)
		}
	}
	if got := string(f.objects["workspace/new.txt"]); got != "brand new" {
		t.Errorf("new.txt stored as %q", got)
	}
}

// A save that ends before progressEvery stores the manifest once, at the end.
func TestAQuickSaveStoresTheManifestOnce(t *testing.T) {
	f := newFakeKrater(t)
	dir := t.TempDir()
	for _, n := range []string{"a.txt", "b.txt", "c.txt"} {
		write(t, filepath.Join(dir, n), n, 0o644)
	}
	manifests := 0
	f.onPut = func(key string) {
		if key == "workspace/"+manifestName {
			manifests++
		}
	}
	s := workspaceSyncer(f, dir)
	s.Restore(context.Background())
	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}
	if manifests != 1 {
		t.Errorf("%d manifests stored, want 1", manifests)
	}
}

// Production, 2026-12-12: pip renamed its temporary `.name.so.XXXXXX` files into place while a save ran, and each
// one failed the whole save ("no such file or directory").
func TestAFileGoneBeforeItsUploadDoesNotFailTheSave(t *testing.T) {
	setForTest(t, &transferWorkers, 1)
	f := newFakeKrater(t)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "kept", 0o644)
	write(t, filepath.Join(dir, "lib", ".libx.so.ynXfNK"), "half-installed", 0o644)
	f.onPut = func(key string) {
		if key == "workspace/a.txt" {
			os.Rename(filepath.Join(dir, "lib", ".libx.so.ynXfNK"), filepath.Join(dir, "lib", "libx.so"))
		}
	}
	s := workspaceSyncer(f, dir)
	s.Restore(context.Background())
	var logged strings.Builder
	log.SetOutput(&logged)
	defer log.SetOutput(os.Stderr)

	if _, err := s.Push(context.Background()); err != nil {
		t.Fatalf("the save failed: %v", err)
	}

	f.mu.Lock()
	for _, e := range storedManifest(t, f).Entries {
		if strings.Contains(e.Path, "ynXfNK") {
			t.Errorf("the manifest names the gone file %s", e.Path)
		}
	}
	f.onPut = nil
	f.mu.Unlock()
	if !strings.Contains(logged.String(), "1 gone before they were sent") {
		t.Errorf("log:\n%s", logged.String())
	}
	// The renamed file goes up with the next save.
	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if got := string(f.objects["workspace/lib/libx.so"]); got != "half-installed" {
		t.Errorf("lib/libx.so stored as %q", got)
	}
}

func TestACheckpointGoneBeforeItsUploadDoesNotFailThePush(t *testing.T) {
	setForTest(t, &transferWorkers, 1)
	f := newFakeKrater(t)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.bin"), "a", 0o644)
	write(t, filepath.Join(dir, "b.bin"), "b", 0o644)
	f.onPut = func(key string) {
		if key == "checkpoints/a.bin" {
			os.Remove(filepath.Join(dir, "b.bin"))
		}
	}
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: f.server.Client()}
	s := NewSyncer(api, "checkpoints", dir, f.server.Client())

	if n, err := s.Push(context.Background()); err != nil || n != 1 {
		t.Fatalf("Push = %d, %v", n, err)
	}
}

// A stored file changed and then renamed while a save runs keeps its stored copy until the save after, which sends
// it under its new name: storage always holds one of the two.
func TestAStoredFileRenamedDuringASaveKeepsItsCopyUntilTheNext(t *testing.T) {
	setForTest(t, &transferWorkers, 1)
	f := newFakeKrater(t)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "a1", 0o644)
	write(t, filepath.Join(dir, "b.txt"), "b1", 0o644)
	old := time.Now().Add(-time.Hour) // the second versions have the same size: only the time tells them apart
	os.Chtimes(filepath.Join(dir, "a.txt"), old, old)
	os.Chtimes(filepath.Join(dir, "b.txt"), old, old)
	ctx := context.Background()
	s := workspaceSyncer(f, dir)
	s.Restore(ctx)
	if _, err := s.Push(ctx); err != nil {
		t.Fatal(err)
	}
	write(t, filepath.Join(dir, "a.txt"), "a2", 0o644)
	write(t, filepath.Join(dir, "b.txt"), "b2", 0o644)
	f.onPut = func(key string) {
		if key == "workspace/a.txt" {
			os.Rename(filepath.Join(dir, "b.txt"), filepath.Join(dir, "c.txt"))
		}
	}

	if _, err := s.Push(ctx); err != nil {
		t.Fatal(err)
	}

	f.mu.Lock()
	named := false
	for _, e := range storedManifest(t, f).Entries {
		named = named || e.Path == "b.txt"
	}
	if !named || string(f.objects["workspace/b.txt"]) != "b1" {
		t.Errorf("b.txt's stored copy wasn't kept (named %v): %v", named, keys(f.objects))
	}
	f.onPut = nil
	f.mu.Unlock()
	if _, err := s.Push(ctx); err != nil {
		t.Fatal(err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if _, ok := f.objects["workspace/b.txt"]; ok || string(f.objects["workspace/c.txt"]) != "b2" {
		t.Errorf("after the next save: %v", keys(f.objects))
	}
}
