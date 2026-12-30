package main

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// storedModel serves a model of a large and a small file, and counts what was asked for.
func storedModel(t *testing.T, k *pollKrater) (model *aheadModel, large string, asked *atomic.Int64) {
	t.Helper()
	quickFiles(t)
	large, asked = strings.Repeat("weights ", 100), &atomic.Int64{}
	files := map[string]string{"model.safetensors": large, "config.json": "{}"}
	said := modelManifest{Version: 1}
	mux, usual := http.NewServeMux(), k.Config.Handler
	mux.HandleFunc("/", usual.ServeHTTP)
	for name, content := range files {
		said.Files = append(said.Files, modelPiece{ID: hexSum([]byte(content)), Name: name, End: int64(len(content)), SHA256: hexSum([]byte(content))})
		mux.HandleFunc("/stored/"+name, func(w http.ResponseWriter, r *http.Request) {
			asked.Add(1)
			http.ServeContent(w, r, "", time.Time{}, strings.NewReader(content))
		})
	}
	mux.HandleFunc("/stored/manifest", func(w http.ResponseWriter, _ *http.Request) { _ = json.NewEncoder(w).Encode(said) })
	k.Config.Handler = mux
	return &aheadModel{ID: job2, Project: project1, Manifest: k.URL + "/stored/manifest", Files: map[string]string{
		"model.safetensors": k.URL + "/stored/model.safetensors", "config.json": k.URL + "/stored/config.json"}}, large, asked
}

func TestAModelComesBeforeAJobNeedsIt(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	model, large, asked := storedModel(t, k)
	a.Config.SharedGB = 3
	k.set(func() { k.answer.PrefetchModel = model })
	a.pollAll()
	kept := filepath.Join(a.State, "shared", project1, keepFolder, "files", hexSum([]byte(large)))
	until(t, "the model is here", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return len(a.ahead.models) == 1 })
	if data, err := os.ReadFile(kept); err != nil || string(data) != large {
		t.Errorf("kept %d bytes, %v", len(data), err)
	}
	if !k.last().FetchesModels || asked.Load() != 1 {
		t.Errorf("said %v, asked for %d files", k.last().FetchesModels, asked.Load())
	}
	a.pollAll() // it isn't read again at each poll
	if a.mu.Lock(); a.ahead.coming != "" || asked.Load() != 1 {
		t.Errorf("again: %q, %d", a.ahead.coming, asked.Load())
	}
	a.mu.Unlock()
}

func TestAModelInAdvanceTakesNoRoomThatAJobNeeds(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	model, _, asked := storedModel(t, k)
	a.Config.SharedGB = 3
	h.mu.Lock()
	h.free = a.Config.ReserveDiskGB<<30 + 100
	h.mu.Unlock()
	k.set(func() { k.answer.PrefetchModel = model })
	a.pollAll()
	until(t, "it gives up", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return len(a.ahead.failed) == 1 })
	if asked.Load() != 0 {
		t.Errorf("asked for %d files", asked.Load())
	}
}

func TestOddModelsInAdvanceAreLeftAlone(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	model, _, asked := storedModel(t, k)
	for name, change := range map[string]func(*aheadModel){
		"a project that is a path": func(m *aheadModel) { m.Project = "../../etc" },
		"an odd id":                func(m *aheadModel) { m.ID = "x" },
		"no shared folder":         func(*aheadModel) { a.Config.SharedGB = 0 },
	} {
		a.Config.SharedGB = 3
		odd := *model
		change(&odd)
		k.set(func() { k.answer.PrefetchModel = &odd })
		a.pollAll()
		if a.mu.Lock(); a.ahead.coming != "" || asked.Load() != 0 {
			t.Errorf("%s: %q", name, a.ahead.coming)
		}
		a.mu.Unlock()
	}
}
