package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeImages is the storage that SIF files come from.
type fakeImages struct {
	*httptest.Server
	mu    sync.Mutex
	data  []byte
	asked []*http.Request
	serve func(w http.ResponseWriter, r *http.Request, n int) bool // n from 1; false: the usual answer
}

func newFakeImages(t *testing.T, data []byte) *fakeImages {
	f := &fakeImages{data: data}
	f.Server = httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		f.asked = append(f.asked, r)
		n, serve, data := len(f.asked), f.serve, f.data
		f.mu.Unlock()
		if serve == nil || !serve(w, r, n) {
			http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(data))
		}
	}))
	t.Cleanup(f.Close)
	old := imageRetry
	imageRetry = 5 * time.Millisecond
	t.Cleanup(func() { imageRetry = old })
	return f
}

// answer sets what it serves. A late request of an earlier test can still read it.
func (f *fakeImages) answer(serve func(w http.ResponseWriter, r *http.Request, n int) bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.serve = serve
}

func sumOf(data []byte) string { s := sha256.Sum256(data); return hex.EncodeToString(s[:]) }

func (f *fakeImages) cache(t *testing.T) *imageCache {
	return &imageCache{Dir: t.TempDir(), Max: 1 << 30, Reserve: func() int64 { return 1 }, HTTP: f.Client(), Free: func(string) (int64, error) { return 1 << 40, nil }}
}

func (f *fakeImages) sif() SIF {
	return SIF{SHA256: sumOf(f.data), Bytes: int64(len(f.data)), URL: f.URL + "/image?X-Signature=secret"}
}

func (f *fakeImages) get(t *testing.T, c *imageCache) (string, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	c.hold(f.sif().SHA256, 1)
	defer c.hold(f.sif().SHA256, -1)
	return c.Get(ctx, f.sif, nil)
}

func testBytes(n int) []byte {
	out := make([]byte, n)
	for i := range out {
		out[i] = byte(i * 7 >> 3)
	}
	return out
}

func TestAnImageIsFetchedOnceAndCheckedEachTime(t *testing.T) {
	f := newFakeImages(t, testBytes(300_000))
	c := f.cache(t)
	for range 2 {
		path, err := f.get(t, c)
		if err != nil {
			t.Fatal(err)
		}
		if data, _ := os.ReadFile(path); !bytes.Equal(data, f.data) {
			t.Fatal("another file")
		}
		if info, _ := os.Stat(path); info.Mode().Perm() != 0o400 {
			t.Errorf("mode %v", info.Mode())
		}
	}
	if len(f.asked) != 1 {
		t.Errorf("%d downloads", len(f.asked))
	}
	if f.asked[0].Header.Get("Authorization") != "" {
		t.Error("the storage got a login")
	}
	// The disk loses a bit: that file never runs.
	path := filepath.Join(c.Dir, f.sif().SHA256+".sif")
	_ = os.Chmod(path, 0o600)
	bad := bytes.Clone(f.data)
	bad[1000] ^= 1
	if err := os.WriteFile(path, bad, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := f.get(t, c); err != nil || len(f.asked) != 2 {
		t.Errorf("%v after %d downloads", err, len(f.asked))
	}
	if data, _ := os.ReadFile(path); !bytes.Equal(data, f.data) {
		t.Error("the bad file is still there")
	}
}

func TestABrokenDownloadGoesOnWithTheLatestLink(t *testing.T) {
	f := newFakeImages(t, testBytes(300_000))
	f.answer(func(w http.ResponseWriter, r *http.Request, n int) bool {
		if n == 1 {
			w.Header().Set("Content-Length", "300000")
			_, _ = w.Write(f.data[:100_000])
			w.(http.Flusher).Flush()
			panic(http.ErrAbortHandler)
		}
		return false
	})
	c, links := f.cache(t), 0
	c.hold(f.sif().SHA256, 1)
	path, err := c.Get(context.Background(), func() SIF {
		links++
		s := f.sif()
		s.URL += fmt.Sprint("&link=", links)
		return s
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if data, _ := os.ReadFile(path); !bytes.Equal(data, f.data) {
		t.Error("another file")
	}
	first, second := f.asked[0], f.asked[1]
	from := 0
	if _, err := fmt.Sscanf(second.Header.Get("Range"), "bytes=%d-", &from); err != nil || from < 1 || from > 100_000 {
		t.Errorf("the second request asked for %q", second.Header.Get("Range"))
	}
	if first.URL.RawQuery == second.URL.RawQuery {
		t.Error("the second request used the old link")
	}
}

func TestAnImageThatIsntWhatKraterSaidNeverRuns(t *testing.T) {
	good := testBytes(100_000)
	other := bytes.Clone(good)
	other[5] ^= 1
	for name, served := range map[string][]byte{"other bytes": other, "longer": append(bytes.Clone(good), 1)} {
		t.Run(name, func(t *testing.T) {
			f := newFakeImages(t, good)
			always := false
			f.answer(func(w http.ResponseWriter, _ *http.Request, n int) bool {
				if n == 1 || always {
					_, _ = w.Write(served)
				}
				return n == 1 || always
			})
			c := f.cache(t)
			if _, err := f.get(t, c); err != nil || len(f.asked) != 2 {
				t.Errorf("wrong once: %v after %d downloads", err, len(f.asked))
			}
			always, f.asked, c = true, nil, f.cache(t)
			if path, err := f.get(t, c); !errors.Is(err, errWrongImage) || len(f.asked) != 2 {
				t.Errorf("wrong always: %q, %v after %d downloads", path, err, len(f.asked))
			}
			if left, _ := os.ReadDir(c.Dir); len(left) != 0 {
				t.Errorf("%v is left", left)
			}
		})
	}
}

func TestAnImageComesOnlyFromItsOwnHTTPSAddress(t *testing.T) {
	f := newFakeImages(t, testBytes(1000))
	plain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write(f.data) }))
	defer plain.Close()
	elsewhere := newFakeImages(t, f.data)
	var logged bytes.Buffer
	log.SetOutput(&logged)
	defer log.SetOutput(os.Stderr)
	f.answer(func(w http.ResponseWriter, r *http.Request, _ int) bool {
		http.Redirect(w, r, elsewhere.URL+"/x?X-Signature=secret", http.StatusFound)
		return true
	})
	for name, change := range map[string]func(*SIF){
		"a redirect":       func(*SIF) {},
		"plain http":       func(s *SIF) { s.URL = plain.URL + "/x?X-Signature=secret" },
		"no link yet":      func(s *SIF) { s.URL = "" },
		"no such host":     func(s *SIF) { s.URL = "https://nowhere.invalid/x?X-Signature=secret" },
		"a broken address": func(s *SIF) { s.URL = "https://a b/x?X-Signature=secret" },
	} {
		c := f.cache(t)
		s := f.sif()
		change(&s)
		err := c.download(context.Background(), s, filepath.Join(c.Dir, "x.part"))
		if err == nil {
			t.Errorf("%s was followed", name)
		} else if strings.Contains(err.Error(), "secret") {
			t.Errorf("%s: the link is in the error: %v", name, err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
		c.hold(s.SHA256, 1)
		if _, err := c.Get(ctx, func() SIF { return s }, nil); err == nil {
			t.Errorf("%s gave an image", name)
		}
		cancel()
	}
	if len(elsewhere.asked) > 0 {
		t.Error("the other place was asked")
	}
	if strings.Contains(logged.String(), "secret") {
		t.Error("the link is in the log")
	}
}

func TestADownloadThatStandsStillIsTriedAgain(t *testing.T) {
	old := stallTimeout
	stallTimeout = 100 * time.Millisecond
	defer func() { stallTimeout = old }()
	f := newFakeImages(t, testBytes(1000))
	f.answer(func(w http.ResponseWriter, r *http.Request, n int) bool {
		if n == 1 {
			w.Header().Set("Content-Length", "1000")
			w.WriteHeader(200)
			w.(http.Flusher).Flush()
			<-r.Context().Done()
		}
		return n == 1
	})
	if _, err := f.get(t, f.cache(t)); err != nil {
		t.Error(err)
	}
}

func TestAnEndlessImageDoesntFillTheDisk(t *testing.T) {
	f := newFakeImages(t, testBytes(1000))
	f.answer(func(w http.ResponseWriter, r *http.Request, _ int) bool {
		for sent := 0; sent < 100<<20 && r.Context().Err() == nil; sent += 1 << 20 {
			if _, err := w.Write(make([]byte, 1<<20)); err != nil {
				break
			}
		}
		return true
	})
	c := f.cache(t)
	part := filepath.Join(c.Dir, "x.part")
	if err := c.download(context.Background(), f.sif(), part); !errors.Is(err, errMismatch) {
		t.Error(err)
	}
	if info, err := os.Stat(part); err != nil || info.Size() > 1001 {
		t.Errorf("%d bytes were written", info.Size())
	}
}

func TestTwoJobsWithOneImageFetchItOnce(t *testing.T) {
	f := newFakeImages(t, testBytes(300_000))
	release := make(chan struct{})
	f.answer(func(http.ResponseWriter, *http.Request, int) bool { <-release; return false })
	c := f.cache(t)
	c.hold(f.sif().SHA256, 2)
	results := make(chan error, 2)
	for range 2 {
		go func() { _, err := c.Get(context.Background(), f.sif, nil); results <- err }()
	}
	// A third one that is stopped doesn't wait for them.
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Millisecond)
	defer cancel()
	time.Sleep(10 * time.Millisecond)
	if _, err := c.Get(ctx, f.sif, nil); !errors.Is(err, context.DeadlineExceeded) {
		t.Error(err)
	}
	close(release)
	for range 2 {
		if err := <-results; err != nil {
			t.Error(err)
		}
	}
	if len(f.asked) != 1 {
		t.Errorf("%d downloads", len(f.asked))
	}
}

func TestTheCacheMakesRoomButNotFromLiveJobs(t *testing.T) {
	f := newFakeImages(t, testBytes(1000))
	c := f.cache(t)
	free := int64(1 << 40)
	c.Free = func(string) (int64, error) { return free, nil }
	put := func(name string, age time.Duration) string {
		sha := sumOf([]byte(name))
		path := filepath.Join(c.Dir, sha+".sif")
		if err := os.WriteFile(path, testBytes(1000), 0o400); err != nil {
			t.Fatal(err)
		}
		at := time.Now().Add(-age)
		_ = os.Chtimes(path, at, at)
		return sha
	}
	has := func(sha string) bool { _, err := os.Stat(filepath.Join(c.Dir, sha+".sif")); return err == nil }
	live, old, newer := put("live", 3*time.Hour), put("old", 2*time.Hour), put("newer", time.Hour)
	c.hold(live, 1)
	if got := c.spare(nil); got != 2000 {
		t.Errorf("%d bytes could go", got)
	}
	if got := c.spare(map[string]int64{live: 1000, old: 1000, sumOf([]byte("absent")): 700}); got != 1000-700 {
		t.Errorf("%d bytes could go beside two jobs whose images are here and one whose isn't", got)
	}
	c.Max = 3000 // one must go: the oldest that no job uses
	if _, err := f.get(t, c); err != nil {
		t.Fatal(err)
	}
	if !has(live) || has(old) || !has(newer) {
		t.Errorf("live %v, old %v, newer %v", has(live), has(old), has(newer))
	}
	// The disk is almost full, and what is left is in use.
	c.Reserve, free = func() int64 { return 10_000 }, 10_500
	if err := c.makeRoom(sumOf([]byte("new")), 1000); !errors.Is(err, errNoRoom) {
		t.Error(err)
	}
	if !has(live) {
		t.Error("a live job lost its image")
	}
}

func TestTwoImagesAtOnceDontShareTheSameRoom(t *testing.T) {
	f, g := newFakeImages(t, testBytes(1000)), newFakeImages(t, testBytes(1001))
	halfway, release := make(chan struct{}), make(chan struct{})
	f.answer(func(w http.ResponseWriter, _ *http.Request, _ int) bool {
		w.Header().Set("Content-Length", "1000")
		_, _ = w.Write(f.data[:400])
		w.(http.Flusher).Flush()
		close(halfway)
		<-release
		_, _ = w.Write(f.data[400:])
		return true
	})
	c := f.cache(t)
	c.Free = func(dir string) (int64, error) { // a disk of 1,701 bytes
		free, files := int64(1701), []os.DirEntry{}
		files, _ = os.ReadDir(dir)
		for _, file := range files {
			if info, err := file.Info(); err == nil {
				free -= info.Size()
			}
		}
		return free, nil
	}
	c.hold(f.sif().SHA256, 1)
	first := make(chan error, 1)
	go func() { _, err := c.Get(context.Background(), f.sif, nil); first <- err }()
	<-halfway
	c.HTTP = g.Client()
	if _, err := g.get(t, c); !errors.Is(err, errNoRoom) {
		t.Errorf("the second one: %v", err)
	}
	// What the first one has written isn't counted twice.
	for range 1000 {
		if info, err := os.Stat(filepath.Join(c.Dir, f.sif().SHA256+".sif.part")); err == nil && info.Size() == 400 {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	small := newFakeImages(t, testBytes(700))
	c.HTTP = small.Client()
	if _, err := small.get(t, c); err != nil {
		t.Errorf("one that fits: %v", err)
	}
	close(release)
	if err := <-first; err != nil {
		t.Fatal(err)
	}
	// One that ended keeps no room, however it ended.
	if len(c.coming) != 0 {
		t.Errorf("still on their way: %v", c.coming)
	}
}

func TestAPartThatCantBeOpenedIsFetchedAgain(t *testing.T) {
	f := newFakeImages(t, testBytes(1000))
	c := f.cache(t)
	if err := os.WriteFile(filepath.Join(c.Dir, f.sif().SHA256+".sif.part"), f.data, 0o400); err != nil {
		t.Fatal(err)
	}
	if _, err := f.get(t, c); err != nil {
		t.Error(err)
	}
}

func TestARunnerThatStandsStillIsGivenUp(t *testing.T) {
	old := stallTimeout
	stallTimeout = 100 * time.Millisecond
	defer func() { stallTimeout = old }()
	f := newFakeImages(t, testBytes(1000))
	f.answer(func(w http.ResponseWriter, r *http.Request, _ int) bool {
		w.Header().Set("Content-Length", "1000")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		return true
	})
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := fetchRunner(ctx, f.Client(), t.TempDir(), f.URL, sumOf(f.data)); err == nil || ctx.Err() != nil {
		t.Errorf("%v, %v", err, ctx.Err())
	}
}

func TestTheRunnerIsTheOneKraterNames(t *testing.T) {
	f := newFakeImages(t, []byte("runner 1"))
	dir, ctx := t.TempDir(), context.Background()
	path, err := fetchRunner(ctx, f.Client(), dir, f.URL+"/", sumOf(f.data))
	if err != nil {
		t.Fatal(err)
	}
	if info, _ := os.Stat(path); info.Mode().Perm() != 0o500 {
		t.Errorf("mode %v", info.Mode())
	}
	if f.asked[0].URL.Path != "/runner/v1/krater-runner" || f.asked[0].Header.Get("Authorization") != "" {
		t.Errorf("asked for %s", f.asked[0].URL)
	}
	if _, err := fetchRunner(ctx, f.Client(), dir, f.URL, sumOf(f.data)); err != nil || len(f.asked) != 1 {
		t.Errorf("the second job: %v after %d downloads", err, len(f.asked))
	}
	_ = os.Chmod(path, 0o700)
	_ = os.WriteFile(path, []byte("changed"), 0o700)
	if _, err := fetchRunner(ctx, f.Client(), dir, f.URL, sumOf(f.data)); err != nil || len(f.asked) != 2 {
		t.Errorf("a changed file: %v after %d downloads", err, len(f.asked))
	}
	if data, _ := os.ReadFile(path); string(data) != "runner 1" {
		t.Error("the changed file is still there")
	}
	if _, err := fetchRunner(ctx, f.Client(), dir, f.URL, sumOf([]byte("runner 2"))); !errors.Is(err, errMismatch) {
		t.Errorf("another runner: %v", err)
	}
	if _, err := fetchRunner(ctx, f.Client(), dir, "http://127.0.0.1:1", sumOf([]byte("3"))); err == nil || !strings.Contains(err.Error(), "https") {
		t.Errorf("plain http: %v", err)
	}
	if left, _ := os.ReadDir(dir); len(left) != 1 {
		t.Errorf("%v is left", left)
	}
}
