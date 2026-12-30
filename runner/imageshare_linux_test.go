package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// imageSite is a storage with one image, and machines that keep images and pass them on.
type imageSite struct {
	*fakeImages
	t       *testing.T
	stored  atomic.Int64 // bytes that left the storage
	machine []*imageMachine
}

type imageMachine struct {
	*siteMachine
	cache *imageCache
	mu    sync.Mutex
	asked [][]string // the failed ones in each question to Krater
}

func newImageSite(t *testing.T, machines, size, rate int) *imageSite {
	s := &imageSite{fakeImages: newFakeImages(t, testBytes(size)), t: t}
	s.answer(func(w http.ResponseWriter, r *http.Request, _ int) bool {
		from := 0
		if _, err := fmt.Sscanf(r.Header.Get("Range"), "bytes=%d-", &from); err == nil {
			w.Header().Set("Content-Range", fmt.Sprintf("bytes %d-%d/%d", from, size-1, size))
			w.WriteHeader(http.StatusPartialContent)
		}
		slowly(w, s.data[from:], rate, &s.stored)
		return true
	})
	for _, m := range newSite(t, machines, 10, 10, 0).machine {
		im := &imageMachine{siteMachine: m, cache: s.cache(t)}
		m.share.images = im.cache
		s.machine = append(s.machine, im)
	}
	return s
}

// get is a job's download on the machine; from says where Krater sends it.
func (s *imageSite) get(ctx context.Context, m *imageMachine, from func(failed []string) *peerFile) error {
	m.cache.hold(s.sif().SHA256, 1)
	defer m.cache.hold(s.sif().SHA256, -1)
	path, err := m.cache.Get(ctx, s.sif, func(_ context.Context, sha string, failed []string) (siteAnswer, error) {
		m.mu.Lock()
		m.asked = append(m.asked, slices.Clone(failed))
		m.mu.Unlock()
		if sha != s.sif().SHA256 {
			return siteAnswer{}, errors.New("another image")
		}
		return siteAnswer{from(failed)}, nil
	})
	if err != nil {
		return err
	}
	if got, err := os.ReadFile(path); err != nil || !bytes.Equal(got, s.data) {
		return fmt.Errorf("another file: %d bytes, %v", len(got), err)
	}
	if info, _ := os.Stat(path); info.Mode().Perm() != 0o400 {
		return fmt.Errorf("others can read it: %v", info.Mode())
	}
	return nil
}

func (s *imageSite) peer(m *imageMachine) *peerFile { return m.peer(imageID(s.sif().SHA256)) }

// has puts a whole image on the machine.
func (s *imageSite) has(m *imageMachine, data []byte) {
	must(s.t, os.WriteFile(filepath.Join(m.cache.Dir, s.sif().SHA256+".sif"), data, 0o400))
}

func (s *imageSite) partOf(m *imageMachine) int64 {
	info, err := os.Stat(filepath.Join(m.cache.Dir, s.sif().SHA256+".sif.part"))
	if err != nil {
		return 0
	}
	return info.Size()
}

func fromNobody([]string) *peerFile { return nil }

func TestMachinesThatStartAtOnceGetAnImageFromStorageOnce(t *testing.T) {
	const machines, size = 6, 4 << 20
	s := newImageSite(t, machines, size, size) // one copy takes about a second
	var wg sync.WaitGroup
	errs := make([]error, machines)
	began := time.Now()
	for n, m := range s.machine {
		from := fromNobody
		if n > 0 {
			from = func([]string) *peerFile { return s.peer(s.machine[n-1]) }
		}
		wg.Go(func() { errs[n] = s.get(t.Context(), m, from) })
	}
	wg.Wait()
	must(t, errors.Join(errs...))
	if got := s.stored.Load(); got != size {
		t.Errorf("%d bytes left the storage, want %d: once", got, size)
	}
	if took := time.Since(began); took > 3*time.Second {
		t.Errorf("it took %s: they waited for whole images", took)
	}
}

func TestABadCopyFromAMachineComesAgainButNotFromThere(t *testing.T) {
	s := newImageSite(t, 3, 1<<20, 0)
	bad := bytes.Clone(s.data)
	bad[700_000]++
	s.has(s.machine[0], bad)
	s.has(s.machine[1], s.data)
	names := []string{s.machine[0].name, s.machine[1].name}
	from := func(failed []string) *peerFile {
		for n, name := range names {
			if !slices.Contains(failed, name) {
				return s.peer(s.machine[n])
			}
		}
		return nil
	}
	last := s.machine[2]
	must(t, s.get(t.Context(), last, from))
	if s.stored.Load() != 0 || len(last.asked) != 2 || !slices.Equal(last.asked[1], names[:1]) {
		t.Errorf("%d bytes from storage; Krater was asked %v", s.stored.Load(), last.asked)
	}
	// Also the next time, and with no other machine it comes from storage.
	must(t, os.Remove(filepath.Join(last.cache.Dir, s.sif().SHA256+".sif")))
	last.asked, names = nil, names[:1]
	must(t, s.get(t.Context(), last, from))
	if s.stored.Load() != 1<<20 || !slices.Equal(last.asked[0], names) {
		t.Errorf("%d bytes from storage; Krater was asked %v", s.stored.Load(), last.asked)
	}
}

func TestAnImageGoesOnWhereItWasWhenAMachineGoesAway(t *testing.T) {
	for name, next := range map[string]bool{"from another machine": true, "from storage": false} {
		t.Run(name, func(t *testing.T) {
			const size = 2 << 20
			s := newImageSite(t, 3, size, 0)
			first, second, last := s.machine[0], s.machine[1], s.machine[2]
			part := s.data[:size/2]
			must(t, os.WriteFile(filepath.Join(first.cache.Dir, s.sif().SHA256+".sif.part"), part, 0o600))
			first.cache.hold(s.sif().SHA256, 1)
			ends := first.cache.starts(s.sif().SHA256) // it is still getting the rest
			s.has(second, s.data)
			done := make(chan error, 1)
			go func() {
				done <- s.get(t.Context(), last, func(failed []string) *peerFile {
					if len(failed) == 0 {
						return s.peer(first)
					}
					if next {
						return s.peer(second)
					}
					return nil
				})
			}()
			until(t, "half of it is here", func() bool { return s.partOf(last) == size/2 })
			began := time.Now()
			ends() // the job there was stopped
			must(t, <-done)
			if took := time.Since(began); took > shareIdle/2 {
				t.Errorf("it took %s to notice", took)
			}
			if want := int64(size / 2 * (1 - btoi(next))); s.stored.Load() != want {
				t.Errorf("%d bytes from storage, want %d", s.stored.Load(), want)
			}
			if !slices.Equal(last.asked[1], []string{first.name}) {
				t.Errorf("Krater was asked %v", last.asked)
			}
		})
	}
}

func TestAMachineThatHangsWithAnImageIsLeft(t *testing.T) {
	s := newImageSite(t, 1, 1<<20, 0)
	hangs := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(s.data[:300_000])
		_ = http.NewResponseController(w).Flush()
		<-r.Context().Done()
	}))
	t.Cleanup(hangs.Close)
	at := hangs.Listener.Addr().(*net.TCPAddr).Port
	must(t, s.get(t.Context(), s.machine[0], func(failed []string) *peerFile {
		if len(failed) > 0 {
			return nil
		}
		return &peerFile{Machine: "m-9", Address: "127.0.0.1", Port: at, Cert: hexSum(hangs.Certificate().Raw), Ticket: "x"}
	}))
	if s.stored.Load() != 1<<20-300_000 {
		t.Errorf("%d bytes from storage", s.stored.Load())
	}
}

func TestAMachineThatSendsTooMuchFillsNoDisk(t *testing.T) {
	s := newImageSite(t, 1, 1<<20, 0)
	endless := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		for block := make([]byte, 1<<20); ; {
			if _, err := w.Write(block); err != nil {
				return
			}
		}
	}))
	t.Cleanup(endless.Close)
	at := endless.Listener.Addr().(*net.TCPAddr).Port
	m := s.machine[0]
	must(t, s.get(t.Context(), m, func(failed []string) *peerFile {
		if len(failed) > 0 {
			return nil
		}
		return &peerFile{Machine: "m-9", Address: "127.0.0.1", Port: at, Cert: hexSum(endless.Certificate().Raw), Ticket: "x"}
	}))
	if s.stored.Load() != 1<<20 || len(m.asked) != 2 {
		t.Errorf("%d bytes from storage; Krater was asked %v", s.stored.Load(), m.asked)
	}
}

func TestWithoutAnAnswerAnImageComesFromStorage(t *testing.T) {
	s := newImageSite(t, 1, 1<<20, 0)
	c := s.machine[0].cache
	fails := func(context.Context, string, []string) (siteAnswer, error) {
		return siteAnswer{}, errors.New("Krater answered 403")
	}
	must(t, c.Ahead(t.Context(), s.sif, fails))
	if s.stored.Load() != 1<<20 || len(c.Names(9)) != 1 {
		t.Errorf("%d bytes from storage", s.stored.Load())
	}
}

func TestMachinesWithoutAWayToEachOtherStopTrying(t *testing.T) {
	s := newImageSite(t, 1, 1<<20, 0)
	free, err := net.Listen("tcp4", "127.0.0.1:0")
	must(t, err)
	closed := free.Addr().(*net.TCPAddr).Port
	free.Close()
	m := s.machine[0]
	must(t, s.get(t.Context(), m, func(failed []string) *peerFile {
		return &peerFile{Machine: fmt.Sprint("m-", 5+len(failed)), Address: "127.0.0.1", Port: closed, Cert: hexSum(nil), Ticket: "x"}
	}))
	if len(m.asked) != siteTries || s.stored.Load() != 1<<20 {
		t.Errorf("asked %d times, %d bytes from storage", len(m.asked), s.stored.Load())
	}
}

func TestAnImageNeedsItsOwnTicket(t *testing.T) {
	s := newImageSite(t, 1, 1<<20, 0)
	m := s.machine[0]
	s.has(m, s.data)
	sum, id, size := s.sif().SHA256, imageID(s.sif().SHA256), int64(len(s.data))
	shareAppear = 10 * time.Millisecond
	try := func(ticketFor, id string, size int64) string {
		body, err := openPeer(t.Context(), m.peer(ticketFor), id, 0, size)
		if err != nil {
			return err.Error()
		}
		defer body.Close()
		data, _ := io.ReadAll(body)
		return fmt.Sprint(len(data))
	}
	for name, c := range map[string]struct{ got, want string }{
		"good": {try(id, id, size), "1048576"},
		"the ticket of a model's file with its sum": {try(sum, id, size), "it answered 403"},
		"as a model's file":                         {try(sum, sum, size), "it answered 404"},
		"another image":                             {try(imageID(hexSum(nil)), imageID(hexSum(nil)), size), "it answered 404"},
		"another size":                              {try(id, id, size-1), "it answered 404"},
	} {
		if c.got != c.want {
			t.Errorf("%s: %s, want %s", name, c.got, c.want)
		}
	}
	if r := m.share.report(m.addresses()); !slices.Equal(r.Files, []string{id}) || len(r.Coming) != 0 {
		t.Errorf("Krater hears of %v and %v", r.Files, r.Coming)
	}
	m.open.Store(false)
	if got := try(id, id, size); got != "it answered 503" {
		t.Errorf("while the partner uses the machine: %s", got)
	}
}

// imageKrater answers the agent's questions for images with this machine, and notes them.
func imageKrater(k *pollKrater, from func() *peerFile) (asked func() []string) {
	var mu sync.Mutex
	var seen []string
	mux, usual := http.NewServeMux(), k.Config.Handler
	mux.Handle("/", usual)
	mux.HandleFunc("/partner/v1/source", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		mu.Lock()
		seen = append(seen, r.Header.Get("Authorization")+" "+strings.TrimSpace(string(body)))
		mu.Unlock()
		_ = json.NewEncoder(w).Encode(siteAnswer{from()})
	})
	k.Config.Handler = mux
	return func() []string { mu.Lock(); defer mu.Unlock(); return slices.Clone(seen) }
}

func TestAnAgentGetsImagesFromTheSiteAndPassesThemOn(t *testing.T) {
	for _, ahead := range []bool{true, false} {
		k, h := newPollKrater(t), &fakeHost{addresses: []localAddress{{Address: "127.0.0.1", Prefix: 8}}}
		a := newAgent(t, k, h) // it has no shared folders, and images need none
		other := newSite(t, 1, 10, 10, 0).machine[0]
		other.share.images = &imageCache{Dir: t.TempDir()}
		image := *k.job(job1).SIF
		must(t, os.WriteFile(filepath.Join(other.share.images.Dir, image.SHA256+".sif"), []byte(k.image), 0o400))
		asked := imageKrater(k, func() *peerFile { return other.peer(imageID(image.SHA256)) })
		free, err := net.Listen("tcp4", "127.0.0.1:0")
		must(t, err)
		port := free.Addr().(*net.TCPAddr).Port
		free.Close()
		k.set(func() { k.answer.Share = &shareOrder{port} })
		a.pollAll()
		if ahead {
			k.set(func() { k.answer.Prefetch = []SIF{image} })
			a.pollAll()
			until(t, "the image is here", func() bool { return len(a.images.Names(9)) == 1 })
		} else {
			running(t, a, k, h, k.job(job1, 0))
		}
		k.set(func() {
			if slices.Contains(k.served, "/sif") {
				t.Errorf("in advance %v: it came from storage", ahead)
			}
		})
		want := fmt.Sprintf(`Bearer %s {"image":"%s","failed":[]}`, a.machines[0].token, image.SHA256)
		if got := asked(); !slices.Equal(got, []string{want}) {
			t.Errorf("in advance %v: Krater was asked %q, want %q", ahead, got, want)
		}
		a.pollAll()
		if r := k.last().Share; r == nil || !slices.Equal(r.Files, []string{imageID(image.SHA256)}) {
			t.Errorf("in advance %v: Krater hears %+v", ahead, r)
		}
	}
}

func TestWithoutAPortNobodyIsAsked(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{addresses: []localAddress{{Address: "127.0.0.1", Prefix: 8}}}
	a := newAgent(t, k, h)
	asked := imageKrater(k, func() *peerFile { return nil })
	running(t, a, k, h, k.job(job1, 0))
	if got := asked(); len(got) != 0 {
		t.Errorf("Krater was asked %q", got)
	}
}
