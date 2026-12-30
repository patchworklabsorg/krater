package main

import (
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestAnImageComesBeforeAJobNeedsIt(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	image := *k.job(job1).SIF
	k.set(func() {
		k.answer.Prefetch = []SIF{{SHA256: "../x", Bytes: 1, URL: k.URL}, {SHA256: image.SHA256, Bytes: 0}, image}
	})
	a.pollAll()
	until(t, "the image is here", func() bool { return slices.Equal(a.images.Names(9), []string{image.SHA256}) })
	a.pollAll()
	if got := k.last().Images; !slices.Equal(got, []string{image.SHA256}) {
		t.Errorf("Krater heard of %v", got)
	}
	served := len(k.served)
	a.pollAll()
	running(t, a, k, h, k.job(job1, 0))
	k.set(func() {
		if n := len(slices.DeleteFunc(slices.Clone(k.served[served:]), func(p string) bool { return p != "/sif" })); n != 0 {
			t.Errorf("the job fetched it %d times again", n)
		}
	})
}

// slowImage sends a part of the image and then waits.
func slowImage(k *pollKrater, h *http.ServeMux) (began, release chan struct{}, ranges func() []string) {
	began, release = make(chan struct{}, 10), make(chan struct{})
	var seen []string
	h.HandleFunc("/slow", func(w http.ResponseWriter, r *http.Request) {
		k.mu.Lock()
		seen = append(seen, r.Header.Get("Range"))
		image, first := k.image, len(seen) == 1
		k.mu.Unlock()
		if !first {
			http.ServeContent(w, r, "", time.Time{}, strings.NewReader(image))
			return
		}
		w.Header().Set("Content-Length", "1000")
		_, _ = w.Write([]byte(image[:100]))
		w.(http.Flusher).Flush()
		began <- struct{}{}
		select {
		case <-release:
		case <-r.Context().Done():
		}
	})
	return began, release, func() []string { k.mu.Lock(); defer k.mu.Unlock(); return slices.Clone(seen) }
}

func TestAJobsOwnDownloadComesFirstAndGoesOnFromThePart(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.image = string(testBytes(1000))
	mux := http.NewServeMux()
	usual := k.Config.Handler
	mux.HandleFunc("/", usual.ServeHTTP)
	k.Config.Handler = mux
	began, release, ranges := slowImage(k, mux)
	defer close(release)
	job := k.job(job1, 0)
	job.SIF.URL = k.URL + "/slow"
	k.set(func() { k.answer.Prefetch = []SIF{*job.SIF} })
	a.pollAll()
	<-began
	until(t, "a part is here", func() bool {
		info, err := os.Stat(filepath.Join(a.State, "images", job.SIF.SHA256+".sif.part"))
		return err == nil && info.Size() == 100
	})
	running(t, a, k, h, job)
	if got := ranges(); !slices.Equal(got, []string{"", "bytes=100-"}) {
		t.Errorf("asked for %q", got)
	}
}

func TestADownloadInAdvanceStops(t *testing.T) {
	for name, end := range map[string]func(*Agent, *pollKrater){
		"when Krater no longer wants it": func(a *Agent, k *pollKrater) {
			k.set(func() { k.answer.Prefetch = nil })
			a.pollAll()
		},
		"when the partner needs the machine": func(a *Agent, _ *pollKrater) { a.setBusy("someone uses the machine") },
	} {
		k, h := newPollKrater(t), &fakeHost{}
		a := newAgent(t, k, h)
		k.image = string(testBytes(1000))
		mux := http.NewServeMux()
		mux.HandleFunc("/", k.Config.Handler.ServeHTTP)
		k.Config.Handler = mux
		began, release, _ := slowImage(k, mux)
		sif := *k.job(job1).SIF
		sif.URL = k.URL + "/slow"
		k.set(func() { k.answer.Prefetch = []SIF{sif} })
		a.pollAll()
		<-began
		end(a, k)
		until(t, name, func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.ahead.coming == "" })
		if len(a.ahead.failed) != 0 || len(a.images.Names(9)) != 0 {
			t.Errorf("%s: failed %v, here %v", name, a.ahead.failed, a.images.Names(9))
		}
		close(release)
	}
}

func TestAnImageInAdvanceTakesNoRoomThatAJobNeeds(t *testing.T) {
	f := newFakeImages(t, testBytes(1000))
	c := f.cache(t)
	free := int64(10_500)
	c.Reserve, c.Free = func() int64 { return 10_000 }, func(string) (int64, error) { return free, nil }
	if err := c.Ahead(t.Context(), f.sif, nil); !errors.Is(err, errNoRoom) || len(f.asked) != 0 {
		t.Errorf("without room: %v, %d requests", err, len(f.asked))
	}
	free = 1 << 30
	wrong := f.sif()
	wrong.SHA256 = sumOf([]byte("another"))
	if err := c.Ahead(t.Context(), func() SIF { return wrong }, nil); !errors.Is(err, errMismatch) || len(c.Names(9)) != 0 {
		t.Errorf("a wrong file: %v, %v", err, c.Names(9))
	}
	if left, _ := filepath.Glob(filepath.Join(c.Dir, "*")); len(left) != 0 {
		t.Errorf("a wrong file is still here: %v", left)
	}
	must(t, c.Ahead(t.Context(), f.sif, nil))
	if len(c.Names(9)) != 1 || len(c.coming) != 0 {
		t.Errorf("here are %v, coming %v", c.Names(9), c.coming)
	}
	// It goes for an image that a job needs.
	c.Max = 1000
	c.hold(wrong.SHA256, 1)
	if err := c.makeRoom(wrong.SHA256, 900); err != nil || len(c.Names(9)) != 0 {
		t.Errorf("%v, %v", err, c.Names(9))
	}
}
