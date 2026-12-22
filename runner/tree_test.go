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
	lower(t, &jailMaxDepth, 3)
	must(t, os.MkdirAll(filepath.Join(base, "a/b/c/d/e"), 0o755))
	deepest := 0
	err := jail.WalkDir(base, func(path string, _ fs.DirEntry, err error) error {
		rel, _ := filepath.Rel(base, path)
		deepest = max(deepest, strings.Count(rel, "/")+1)
		return err
	})
	if !errors.Is(err, errPartWalked) {
		t.Errorf("got %v, want errPartWalked", err)
	}
	if deepest != 3 {
		t.Errorf("went %d deep, want 3", deepest)
	}
}

func TestAJailOpensNoLinkToItsOwnFiles(t *testing.T) {
	jail, base, _ := jailed(t)
	must(t, os.Mkdir(filepath.Join(base, "inputs"), 0o755))
	must(t, os.WriteFile(filepath.Join(base, "inputs", "real"), []byte("x"), 0o600))
	must(t, os.Symlink("../inputs/real", filepath.Join(base, "checkpoints", "link")))
	if file, err := jail.Open(filepath.Join(base, "checkpoints", "link")); err == nil {
		file.Close()
		t.Error("opened a link that stays inside")
	}
	// Swapped between the look and the open.
	info, err := jail.root.Lstat("checkpoints/link")
	must(t, err)
	if _, err := jail.openSame("checkpoints/link", info); !errors.Is(err, errSwapped) {
		t.Errorf("a swapped file: %v", err)
	}
}

// lower sets a limit for one test.
func lower(t *testing.T, limit *int, to int) {
	was := *limit
	*limit = to
	t.Cleanup(func() { *limit = was })
}

func TestAPushPastTheLimitsSavesWhatItCanAndSaysSo(t *testing.T) {
	for what, limit := range map[string]struct {
		of *int
		to int
	}{
		"entries": {&jailMaxEntries, 4}, "names": {&jailMaxPathBytes, 100}, "one name": {&jailMaxPath, 60}, "depth": {&jailMaxDepth, 1},
	} {
		t.Run(what, func(t *testing.T) {
			f := newFakeKrater(t)
			s, dir, _ := jailedSyncer(t, f)
			must(t, os.MkdirAll(filepath.Join(dir, "z", "deep"), 0o755))
			must(t, os.WriteFile(filepath.Join(dir, "a.pt"), []byte("x"), 0o644))
			for _, name := range []string{"1", "2", "deep/3", strings.Repeat("n", 60)} {
				must(t, os.WriteFile(filepath.Join(dir, "z", name), []byte("x"), 0o644))
			}
			lower(t, limit.of, limit.to)
			n, err := s.Push(context.Background())
			if !errors.Is(err, errPartWalked) || n == 0 || n != len(f.objects) || n >= 5 {
				t.Errorf("pushed %d (stored %v), %v", n, keys(f.objects), err)
			}
		})
	}
}

func TestARetryDoesNotRepeatAPartWalk(t *testing.T) {
	tries := 0
	err := retry(context.Background(), time.Minute, func() error { tries++; return fmt.Errorf("x: %w", errPartWalked) })
	if tries != 1 || err == nil {
		t.Errorf("%d tries, %v", tries, err)
	}
}

func TestAPushStopsWithItsContext(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, _ := jailedSyncer(t, f)
	must(t, os.WriteFile(filepath.Join(dir, "a"), []byte("x"), 0o644))
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := s.Push(ctx); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v", err)
	}
}

func TestAFilesNameCannotForgeALogLine(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, _ := jailedSyncer(t, f)
	for i := range maxFailureLines + 5 {
		must(t, os.WriteFile(filepath.Join(dir, fmt.Sprintf("%d\nFORGED", i)), []byte("x"), 0o200)) // can't be read
	}
	var out bytes.Buffer
	previous := log.Writer()
	log.SetOutput(&out)
	defer log.SetOutput(previous)
	_, err := s.Push(context.Background())
	if lines := strings.Count(out.String(), "\n"); lines != maxFailureLines+1 || err == nil || strings.Contains(err.Error(), "\n") {
		t.Errorf("%d lines, %v:\n%s", lines, err, out.String())
	}
}

func TestAJobCannotFillTheRunnersMemoryWithOldNames(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, _ := jailedSyncer(t, f)
	for i := range 5 {
		name := filepath.Join(dir, fmt.Sprint(i))
		must(t, os.WriteFile(name, []byte("x"), 0o644))
		_, err := s.Push(context.Background())
		must(t, err)
		must(t, os.Remove(name))
	}
	if len(s.uploaded) != 1 {
		t.Errorf("keeps %v", s.uploaded)
	}
}
