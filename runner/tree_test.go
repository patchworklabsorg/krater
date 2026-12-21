package main

import (
	"context"
	"errors"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// jailed is a job's folder with a jail on it, and a secret file outside.
func jailed(t *testing.T) (*jailTree, string, string) {
	t.Helper()
	top := t.TempDir()
	base := filepath.Join(top, "data")
	secret := filepath.Join(top, "id_ed25519")
	for _, dir := range []string{base, filepath.Join(base, "checkpoints")} {
		if err := os.Mkdir(dir, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(secret, []byte("SECRET"), 0o600); err != nil {
		t.Fatal(err)
	}
	jail, err := newJailTree(base)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { jail.Close() })
	return jail, jail.base, secret
}

func jailedSyncer(t *testing.T, f *fakeKrater) (*Syncer, string, string) {
	jail, base, secret := jailed(t)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", filepath.Join(base, "checkpoints"), http.DefaultClient)
	s.Files = jail
	return s, s.Dir, secret
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestAJailedPushUploadsRegularFilesAndNothingElse(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, secret := jailedSyncer(t, f)
	must(t, os.WriteFile(filepath.Join(dir, "good.pt"), []byte("good"), 0o644))
	must(t, os.Symlink(secret, filepath.Join(dir, "link.pt")))
	must(t, os.Symlink(filepath.Dir(secret), filepath.Join(dir, "linkdir")))
	must(t, os.Symlink("../../id_ed25519", filepath.Join(dir, "relative.pt")))
	must(t, syscall.Mkfifo(filepath.Join(dir, "fifo.pt"), 0o644))
	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}
	if len(f.objects) != 1 || string(f.objects["checkpoints/good.pt"]) != "good" {
		t.Fatalf("stored %v, want only good.pt", keys(f.objects))
	}
}

func TestAJailOpensNoLinkOrFifoAndNeverWaits(t *testing.T) {
	jail, base, secret := jailed(t)
	must(t, os.Symlink(secret, filepath.Join(base, "link")))
	must(t, os.Symlink(filepath.Dir(secret), filepath.Join(base, "dir")))
	must(t, syscall.Mkfifo(filepath.Join(base, "fifo"), 0o644))
	for _, name := range []string{"link", "dir/id_ed25519", "fifo", "checkpoints", "../id_ed25519"} {
		done := make(chan error, 1)
		go func() {
			file, err := jail.Open(filepath.Join(base, name))
			if err == nil {
				file.Close()
			}
			done <- err
		}()
		select {
		case err := <-done:
			if err == nil {
				t.Errorf("opened %s", name)
			}
		case <-time.After(5 * time.Second):
			t.Fatalf("opening %s hangs", name)
		}
	}
	// The folder itself swapped for a link to the outside.
	must(t, os.Rename(filepath.Join(base, "checkpoints"), filepath.Join(base, "was")))
	must(t, os.Symlink(filepath.Dir(secret), filepath.Join(base, "checkpoints")))
	if _, err := jail.Open(filepath.Join(base, "checkpoints", "id_ed25519")); err == nil {
		t.Error("read through a swapped folder")
	}
	found := 0
	_ = jail.WalkDir(filepath.Join(base, "checkpoints"), func(string, fs.DirEntry, error) error { found++; return nil })
	if found > 0 {
		t.Errorf("walked %d entries of a folder that is a link", found)
	}
}

func TestAJailWritesNothingOutside(t *testing.T) {
	jail, base, secret := jailed(t)
	outside := filepath.Dir(secret)
	must(t, os.Symlink(secret, filepath.Join(base, "link")))
	must(t, os.Symlink(outside, filepath.Join(base, "dir")))

	file, err := jail.Create(filepath.Join(base, "link")) // replaces the link, doesn't write through it
	must(t, err)
	_, err = file.WriteString("overwritten")
	must(t, err)
	file.Close()
	if _, err := jail.Create(filepath.Join(base, "dir", "new")); err == nil {
		t.Error("created a file through a linked folder")
	}
	if err := jail.MkdirAll(filepath.Join(base, "dir", "sub")); err == nil {
		t.Error("made a folder through a link")
	}
	if err := jail.Rename(filepath.Join(base, "link"), filepath.Join(base, "dir", "moved")); err == nil {
		t.Error("moved a file through a link")
	}
	if err := jail.Remove(filepath.Join(base, "dir", "id_ed25519")); err == nil {
		t.Error("removed a file through a link")
	}
	if data, _ := os.ReadFile(secret); string(data) != "SECRET" {
		t.Errorf("the file outside is now %q", data)
	}
	if entries, _ := os.ReadDir(outside); len(entries) != 2 {
		t.Errorf("outside now holds %v", entries)
	}
}

func TestSwappingAFileForALinkDuringPushesNeverUploadsTheTarget(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, secret := jailedSyncer(t, f)
	name := filepath.Join(dir, "swap.pt")
	var stop atomic.Bool
	done := make(chan struct{})
	go func() {
		defer close(done)
		for !stop.Load() {
			_ = os.Remove(name)
			_ = os.WriteFile(name, []byte("SECRE1"), 0o644) // as long as the secret, so the size can't tell
			_ = os.Remove(name)
			_ = os.Symlink(secret, name)
		}
	}()
	for end := time.Now().Add(2 * time.Second); time.Now().Before(end); {
		_, _ = s.Push(context.Background())
		if strings.Contains(string(f.object("checkpoints/swap.pt")), "SECRET") {
			t.Error("uploaded the file the link names")
			break
		}
	}
	stop.Store(true)
	<-done
}

func TestARestoreIntoAJailStaysInside(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, secret := jailedSyncer(t, f)
	f.objects["checkpoints/sub/id_ed25519"] = []byte("from storage")
	f.objects["checkpoints/ok.pt"] = []byte("ok")
	must(t, os.Symlink(filepath.Dir(secret), filepath.Join(dir, "sub")))
	_, _ = s.Restore(context.Background())
	if data, _ := os.ReadFile(secret); string(data) != "SECRET" {
		t.Errorf("a restore wrote through a link: %q", data)
	}
	if data, _ := os.ReadFile(filepath.Join(dir, "ok.pt")); string(data) != "ok" {
		t.Errorf("ok.pt is %q", data)
	}
}

func TestAJailedWalkIsBounded(t *testing.T) {
	jail, base, _ := jailed(t)
	oldEntries, oldDepth := jailMaxEntries, jailMaxDepth
	defer func() { jailMaxEntries, jailMaxDepth = oldEntries, oldDepth }()
	jailMaxDepth = 3
	must(t, os.MkdirAll(filepath.Join(base, "a/b/c/d/e"), 0o755))
	deepest := 0
	must(t, jail.WalkDir(base, func(path string, _ fs.DirEntry, err error) error {
		rel, _ := filepath.Rel(base, path)
		deepest = max(deepest, strings.Count(rel, "/")+1)
		return err
	}))
	if deepest != 3 {
		t.Errorf("went %d deep, want 3", deepest)
	}
	jailMaxEntries = 2
	err := jail.WalkDir(base, func(string, fs.DirEntry, error) error { return nil })
	if !errors.Is(err, errTooManyEntries) {
		t.Errorf("got %v, want errTooManyEntries", err)
	}
}
