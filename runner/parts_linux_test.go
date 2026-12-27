package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func quickParts(t *testing.T) {
	t.Helper()
	look := arriveLook
	arriveLook = 10 * time.Millisecond
	t.Cleanup(func() { arriveLook = look })
}

func TestAModelInPartsComesWhileItArrives(t *testing.T) {
	quickFiles(t)
	quickParts(t)
	f := newFakeKrater(t)
	want := f.tinyModel(4)
	var there atomic.Int64
	f.inParts(func(string) int64 { return there.Load() })
	f.command = `test "$(cat $KRATER_MODEL_DIR/layer-3.bin)" = "$(printf 'd%.0s' $(seq 103))"`
	cfg := f.cfg(t)
	cfg.Keep = newKeep(t, t.TempDir(), 1<<40)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for range 3 {
			time.Sleep(300 * time.Millisecond)
			there.Add(1)
		}
	}()
	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)
	<-done
	if code != 0 || err != nil || there.Load() != 3 {
		t.Fatalf("Run = %d, %v, with %d parts\n%s", code, err, there.Load(), f.object("logs/attempt-1.log"))
	}
	same(t, modelIn(t, cfg), want)
}

func TestAPartialOrFailedModelNeverReachesTheCommand(t *testing.T) {
	quickFiles(t)
	quickParts(t)
	for _, broken := range []string{"another file", "gone"} {
		f := newFakeKrater(t)
		f.tinyModel(2)
		f.inParts(nil)
		if broken == "gone" {
			f.parts = func(partsAsk) (partsAnswer, bool) { return partsAnswer{}, false }
		} else {
			f.objects["model/layer-1.bin"] = []byte(strings.Repeat("?", 101)) // each part has its sum, the file hasn't
		}
		f.command = "touch $KRATER_OUTPUT_DIR/ran"
		if code, _ := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); code == 0 || f.object("outputs/ran") != nil {
			t.Errorf("%s: Run = %d", broken, code)
		}
	}
}

func TestAPieceIsReadAcrossParts(t *testing.T) {
	quickFiles(t)
	f := newFakeKrater(t)
	f.tinyModel(3)
	f.inParts(nil)
	content := string(f.objects["model/layer-2.bin"])
	whole := f.manifest["files"].([]map[string]any)[3]
	header := "{}"
	f.manifest["pieces"] = []map[string]any{{"id": hexSum([]byte("piece")), "file": "layer-2.bin", "name": "piece.safetensors", "start": 30,
		"end": 95, "header": header, "sha256": hexSum([]byte(content[30:95])), "layer": 0}}
	if whole["name"] != "layer-2.bin" {
		t.Fatal(whole["name"])
	}
	f.model = map[string]any{"name": "acme/tiny", "partition": []int{1}}
	f.command = "true"
	cfg := f.cfg(t)
	if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
		t.Fatalf("Run = %d, %v\n%s", code, err, f.object("logs/attempt-1.log"))
	}
	if got := modelIn(t, cfg)["piece.safetensors"]; got != string(littleEndian(2))+header+content[30:95] {
		t.Errorf("the piece is %q", got)
	}
}

// arriving makes the site's file one that Krater gets part by part, `there` parts so far.
func (s *aSite) arriving(part int, there *atomic.Int64) {
	store := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		n, _ := strconv.Atoi(r.URL.Path[1:])
		var from, to int
		_, _ = fmt.Sscanf(r.Header.Get("Range"), "bytes=%d-%d", &from, &to)
		w.WriteHeader(http.StatusPartialContent)
		m, _ := w.Write(s.content[n*part+from : n*part+to+1])
		s.stored.Add(int64(m))
	}))
	s.t.Cleanup(store.Close)
	sums, each := s.file.Blocks, part/int(s.file.BlockBytes)
	s.file.Blocks, s.file.PartBytes, s.file.Whole = nil, int64(part), s.file.ID
	s.parts = func(_ context.Context, q partsAsk) (partsAnswer, error) {
		total := int64((len(s.content) + part - 1) / part)
		now := min(there.Load(), total)
		answer := partsAnswer{Coming: now < total}
		for n := q.First; n < now; n++ {
			answer.Parts = append(answer.Parts, storedPart{URL: store.URL + "/" + strconv.FormatInt(n, 10),
				Blocks: sums[int(n)*each : min((int(n)+1)*each, len(sums))]})
		}
		return answer, nil
	}
}

func TestASitePassesAModelOnWhileItArrivesAlsoThroughAPause(t *testing.T) {
	const machines, size, part = 4, 2 << 20, 256 << 10
	s := newSite(t, machines, size, 64<<10, 0)
	quickParts(t)
	var there atomic.Int64
	s.arriving(part, &there)
	var wg sync.WaitGroup
	errs := make([]error, machines)
	for n, m := range s.machine {
		l := s.loader(m, projectID(n), func(q siteAsk) *peerFile {
			if n == 0 || len(q.Failed) > 0 {
				return nil
			}
			return s.machine[n-1].peer(s.file.ID)
		})
		wg.Go(func() { errs[n] = s.get(l) })
	}
	go func() {
		for n := range int64(8) {
			pause := 20 * time.Millisecond
			if n == 4 {
				pause = 2 * sharePatience // Hugging Face brings nothing for so long
			}
			time.Sleep(pause)
			there.Add(1)
		}
	}()
	wg.Wait()
	must(t, errors.Join(errs...))
	if got := s.stored.Load(); got != size {
		t.Errorf("%d bytes left the store, want %d: once", got, size)
	}
}

func TestAModelInPartsInAdvance(t *testing.T) {
	k, a, _, _ := storeAgent(t, &fakeHost{})
	model, large, _ := storedModel(t, k)
	model.Public, model.Files = true, nil
	id, block := hexSum([]byte(large)), len(large)/2
	mux, usual := http.NewServeMux(), k.Config.Handler
	mux.HandleFunc("/", usual.ServeHTTP)
	mux.HandleFunc("/stored/manifest", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(modelManifest{Version: 1, Files: []modelPiece{{ID: id, Name: "model.safetensors",
			End: int64(len(large)), SHA256: id, PartBytes: int64(block), BlockBytes: int64(block)}}})
	})
	mux.HandleFunc("/stored/part", func(w http.ResponseWriter, r *http.Request) {
		n, _ := strconv.Atoi(r.URL.Query().Get("n"))
		http.ServeContent(w, r, "", time.Time{}, strings.NewReader(large[n*block:(n+1)*block]))
	})
	mux.HandleFunc("/partner/v1/parts", func(w http.ResponseWriter, r *http.Request) {
		var q partsAsk
		if err := json.NewDecoder(r.Body).Decode(&q); err != nil || q.File != id || r.Header.Get("Authorization") == "" {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		_ = json.NewEncoder(w).Encode(partsAnswer{Parts: []storedPart{{URL: k.URL + "/stored/part?n=" + strconv.FormatInt(q.First, 10)}},
			Coming: q.First == 0})
	})
	k.Config.Handler = mux
	k.set(func() { k.answer.PrefetchModel = model })
	a.pollAll()
	until(t, "the model is here", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return len(a.ahead.models) == 1 })
	if data, err := os.ReadFile(filepath.Join(a.State, "models", keptFiles, id)); err != nil || string(data) != large || !k.last().ModelParts {
		t.Errorf("kept %d bytes, %v", len(data), err)
	}
}
