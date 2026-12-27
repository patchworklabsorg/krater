package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"log"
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

func quickFiles(t *testing.T) {
	quickCopies(t)
	from, input, look, patience, part, first := keepFrom, largeInput, fileLook, filePatience, partLook, retryFirstWait
	keepFrom, largeInput, fileLook, filePatience, partLook = 10, 10, 20*time.Millisecond, 300*time.Millisecond, 10*time.Millisecond
	retryFirstWait = 10 * time.Millisecond
	t.Cleanup(func() {
		keepFrom, largeInput, fileLook, filePatience, partLook, retryFirstWait = from, input, look, patience, part, first
	})
}

func newKeep(t *testing.T, shared string, most int64) *fileKeep {
	t.Helper()
	k, err := newFileKeep(shared, most, func() int64 { return 1 << 40 })
	must(t, err)
	k.inJob = filepath.Join(shared, keepFolder)
	t.Cleanup(k.Close)
	return k
}

func hexSum(data []byte) string { return fmt.Sprintf("%x", sha256.Sum256(data)) }

// tinyModel has a file for each layer, one with what comes before and after them, and a small one.
func (f *fakeKrater) tinyModel(layers int) map[string]string {
	want := map[string]string{"config.json": "{}"}
	for n := range layers {
		want[fmt.Sprintf("layer-%d.bin", n)] = strings.Repeat(string(rune('a'+n)), 100+n)
	}
	files := []map[string]any{}
	for name, content := range want {
		f.objects["model/"+name] = []byte(content)
		files = append(files, map[string]any{"id": hexSum([]byte(name + content)), "name": name, "end": len(content),
			"sha256": hexSum([]byte(content))})
	}
	slices.SortFunc(files, func(a, b map[string]any) int { return strings.Compare(a["name"].(string), b["name"].(string)) })
	f.model = map[string]any{"name": "acme/tiny"}
	f.manifest = map[string]any{"version": 1, "files": files}
	return want
}

// inParts stores the model's files in parts of 40 bytes with blocks of 20. `arrived` says how many of a file's parts are
// there; nil: all.
func (f *fakeKrater) inParts(arrived func(name string) int64) {
	files := f.manifest["files"].([]map[string]any)
	f.parts = func(q partsAsk) (partsAnswer, bool) {
		for _, file := range files {
			if file["id"] != q.File {
				continue
			}
			name := file["name"].(string)
			content := f.objects["model/"+name]
			total := int64(len(content)+39) / 40
			there := total
			if arrived != nil {
				there = min(arrived(name), total)
			}
			answer := partsAnswer{Coming: there < total}
			for n := q.First; n < there && len(answer.Parts) < 2; n++ {
				key := fmt.Sprintf("model-parts/%s/%d", name, n)
				part := content[n*40 : min(n*40+40, int64(len(content)))]
				f.objects[key] = part
				each := storedPart{URL: f.server.URL + "/storage/" + key}
				for at := 0; at < len(part); at += 20 {
					each.Blocks = append(each.Blocks, hexSum(part[at:min(at+20, len(part))]))
				}
				answer.Parts = append(answer.Parts, each)
			}
			return answer, true
		}
		return partsAnswer{}, false
	}
	for _, file := range files {
		if file["name"] != "config.json" {
			file["part_bytes"], file["block_bytes"] = 40, 20
		}
	}
}

func modelIn(t *testing.T, cfg Config) map[string]string {
	t.Helper()
	dir, got := filepath.Join(filepath.Dir(cfg.InputDir), "model"), map[string]string{}
	entries, err := os.ReadDir(dir)
	must(t, err)
	for _, e := range entries {
		data, err := os.ReadFile(filepath.Join(dir, e.Name()))
		must(t, err)
		got[e.Name()] = string(data)
	}
	return got
}

func (f *fakeKrater) modelReads() (reads []string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	for _, r := range f.reads {
		if strings.HasPrefix(r, "model/") || strings.HasPrefix(r, "inputs/") {
			reads = append(reads, r)
		}
	}
	return reads
}

func same(t *testing.T, got, want map[string]string) {
	t.Helper()
	if len(got) != len(want) {
		t.Errorf("%d files, want %d: %v", len(got), len(want), got)
	}
	for name, content := range want {
		if got[name] != content {
			t.Errorf("%s = %.40q, want %.40q", name, got[name], content)
		}
	}
}

// --- one machine ---

func TestARentedMachineGetsTheModelAndAStoppedOneGoesOnWithIt(t *testing.T) {
	quickFiles(t)
	f := newFakeKrater(t)
	want := f.tinyModel(5)
	f.command = `test "$(cat $KRATER_MODEL_DIR/config.json)" = "{}" && echo $KRATER_MODEL > $KRATER_OUTPUT_DIR/name`
	cfg := f.cfg(t)
	for range 2 { // the second time on the same disk
		if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
			t.Fatalf("Run = %d, %v\n%s", code, err, f.objects["logs/attempt-1.log"])
		}
		same(t, modelIn(t, cfg), want)
	}
	if n := len(f.modelReads()); n != 6 {
		t.Errorf("%d reads of storage, want 6", n)
	}
	if string(f.objects["outputs/name"]) != "acme/tiny\n" {
		t.Errorf("the job saw %q", f.objects["outputs/name"])
	}
}

func TestTheHeartbeatsSayHowFarTheModelIs(t *testing.T) {
	quickFiles(t)
	f := newFakeKrater(t)
	f.tinyModel(3)
	says := func(b map[string]any) bool { return b["phase"] == "restoring" && b["files_total"] == 305.0 }
	f.unreadable, f.command = "model/layer-1.bin", "sleep 1.5" // until a heartbeat has it; /start says one each second
	go func() {
		for done := false; !done; time.Sleep(10 * time.Millisecond) {
			f.mu.Lock()
			if done = slices.ContainsFunc(f.heartbeats, says) || t.Context().Err() != nil; done {
				f.unreadable = ""
			}
			f.mu.Unlock()
		}
	}()
	if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
		t.Fatalf("Run = %d, %v", code, err)
	}
	if !slices.ContainsFunc(f.heartbeats, says) {
		t.Errorf("heartbeats: %v", f.heartbeats)
	}
	running := slices.DeleteFunc(f.heartbeats, func(b map[string]any) bool { return b["phase"] == "restoring" })
	for _, b := range running {
		if _, still := b["files_total"]; still {
			t.Errorf("they still say so once all is there: %v", b)
		}
	}
	if len(running) == 0 {
		t.Error("no heartbeat while the command ran")
	}
}

func TestALargeFileCountsWhileItComes(t *testing.T) {
	var got bytes.Buffer
	var count atomic.Int64
	in, out := io.Pipe()
	ended := make(chan error, 1)
	go func() { _, err := io.Copy(countWriter{&got, &count}, in); ended <- err }()
	for want := int64(5); want <= 15; want += 5 {
		_, _ = out.Write([]byte("12345"))
		for end := time.Now().Add(5 * time.Second); count.Load() != want; time.Sleep(time.Millisecond) {
			if time.Now().After(end) {
				t.Fatalf("%d bytes counted, want %d", count.Load(), want)
			}
		}
	}
	out.Close()
	if err := <-ended; err != nil || got.Len() != 15 {
		t.Errorf("%d bytes, %v", got.Len(), err)
	}
}

func TestTheNextJobFindsTheModelAndADamagedFileComesAgain(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	f := newFakeKrater(t)
	want := f.tinyModel(5)
	f.command = "true"
	run := func() {
		t.Helper()
		cfg := onHost(t, f, &plainSandbox{}, nil)
		cfg.Keep = newKeep(t, shared, 1<<30)
		f.mu.Lock()
		f.reads = nil
		f.mu.Unlock()
		if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
			t.Fatalf("Run = %d, %v\n%s", code, err, f.object("logs/attempt-1.log"))
		}
		same(t, modelIn(t, cfg), want)
	}
	run()
	if n := len(f.modelReads()); n != 6 {
		t.Errorf("%d reads at first, want 6", n)
	}
	run()
	if got := f.modelReads(); fmt.Sprint(got) != "[model/config.json bytes=0-1]" { // too small to keep
		t.Errorf("the second job read %v", got)
	}
	if log := string(f.object("logs/attempt-1.log")); !strings.Contains(log, "were on this machine already") {
		t.Errorf("its log doesn't say so:\n%s", log)
	}
	kept, _ := filepath.Glob(filepath.Join(shared, keepFolder, "files", "*"))
	must(t, os.Chmod(kept[0], 0o644))
	data, _ := os.ReadFile(kept[0])
	data[7]++
	must(t, os.WriteFile(kept[0], data, 0o644))
	run()
	if n := len(f.modelReads()); n != 2 {
		t.Errorf("after one damaged file: %v", f.modelReads())
	}
}

func TestAModelThatNeverComesRightEndsTheJob(t *testing.T) {
	quickFiles(t)
	f := newFakeKrater(t)
	f.tinyModel(2)
	f.objects["model/layer-1.bin"][3]++
	f.command = "touch $KRATER_OUTPUT_DIR/ran"
	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)
	if code != SetupFailed || err == nil || len(f.setupErrors) != 1 || !strings.Contains(f.setupErrors[0], "layer-1.bin") {
		t.Errorf("Run = %d, %v, %q", code, err, f.setupErrors)
	}
	if f.objects["outputs/ran"] != nil {
		t.Error("the command ran")
	}
}

func TestADownloadThatBreaksOffGoesOnWhereItWas(t *testing.T) {
	quickFiles(t)
	content := bytes.Repeat([]byte("0123456789"), 50_000)
	var asked []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked = append(asked, r.Header.Get("Range"))
		if len(asked) <= 3 {
			var from, to int
			fmt.Sscanf(r.Header.Get("Range"), "bytes=%d-%d", &from, &to)
			w.Header().Set("Content-Length", fmt.Sprint(to-from+1))
			w.WriteHeader(http.StatusPartialContent)
			_, _ = w.Write(content[from : from+100_000])
			panic(http.ErrAbortHandler)
		}
		http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(content))
	}))
	server.Config.ErrorLog = log.New(io.Discard, "", 0)
	defer server.Close()
	l := newLoader(http.DefaultClient, nil, nil, &storedURLs{ask: func(context.Context) (map[string]string, error) {
		return map[string]string{"x": server.URL}, nil
	}}, "inputs")
	path := filepath.Join(t.TempDir(), "x")
	must(t, l.allFromStorage(context.Background(), []largeFile{{ID: "x", Path: path, Stored: "x", Start: 10, End: 500_000, SHA256: hexSum(content[10:])}}))
	got, _ := os.ReadFile(path)
	if !bytes.Equal(got, content[10:]) {
		t.Errorf("%d bytes came", len(got))
	}
	if len(asked) != 4 || asked[0] != "bytes=10-499999" || asked[3] == asked[0] {
		t.Errorf("asked for %v", asked)
	}
}

func TestAJobMayChangeItsInputsAndTheNextOneGetsThemAsTheyWere(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	f := newFakeKrater(t)
	f.inputs = true
	f.objects["inputs/data/big.csv"], f.objects["inputs/small"] = bytes.Repeat([]byte("row\n"), 1000), []byte("s")
	f.command = "true"
	for i := range 3 {
		cfg := onHost(t, f, &plainSandbox{}, nil)
		cfg.Keep = newKeep(t, shared, 1<<30)
		if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
			t.Fatalf("Run = %d, %v", code, err)
		}
		path := filepath.Join(cfg.InputDir, "data", "big.csv")
		got, err := os.ReadFile(path)
		if err != nil || !bytes.Equal(got, f.objects["inputs/data/big.csv"]) {
			t.Fatalf("job %d got %d bytes, %v", i, len(got), err)
		}
		must(t, os.WriteFile(path, []byte("changed"), 0o644))
		if i == 1 { // a kept one that is damaged is noticed as it is copied
			for _, kept := range f.keptIn(t, shared) {
				must(t, os.Chmod(kept, 0o644))
				must(t, os.WriteFile(kept, bytes.Repeat([]byte("bad\n"), 1000), 0o644))
			}
		}
	}
	big := slices.DeleteFunc(f.modelReads(), func(r string) bool { return !strings.Contains(r, "big") })
	if len(big) != 2 {
		t.Errorf("read %v, want twice: at first and after the damage", big)
	}
}

func (f *fakeKrater) keptIn(t *testing.T, shared string) (kept []string) {
	all, _ := filepath.Glob(filepath.Join(shared, keepFolder, "files", "*"))
	for _, path := range all {
		if !strings.HasSuffix(path, ".sum") {
			kept = append(kept, path)
		}
	}
	return kept
}

// --- what is kept ---

func fileOf(name string, size int) (largeFile, []byte) {
	data := bytes.Repeat([]byte(name), size/len(name)+1)[:size]
	return largeFile{ID: hexSum([]byte(name)), Path: name, End: int64(size), SHA256: hexSum(data)}, data
}

func writes(data []byte, calls *atomic.Int32) func(*os.File, int64, hash.Hash) error {
	return func(out *os.File, have int64, sum hash.Hash) error {
		calls.Add(1)
		_, err := io.MultiWriter(out, sum).Write(data[have:])
		return err
	}
}

func TestTwoJobsAtOnceGetAFileOnce(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	f, data := fileOf("weights", 100_000)
	var calls atomic.Int32
	var wg sync.WaitGroup
	for range 4 {
		k := newKeep(t, shared, 1<<30)
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := k.Get(context.Background(), f, func(out *os.File, have int64, sum hash.Hash) error {
				time.Sleep(100 * time.Millisecond)
				return writes(data, &calls)(out, have, sum)
			})
			if err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if calls.Load() != 1 {
		t.Errorf("it came %d times", calls.Load())
	}
}

func TestAStuckJobHoldsNobodyUp(t *testing.T) {
	quickFiles(t)
	patience := partPatience
	partPatience = 100 * time.Millisecond
	defer func() { partPatience = patience }()
	shared := t.TempDir()
	f, data := fileOf("weights", 1000)
	one, two := newKeep(t, shared, 1<<30), newKeep(t, shared, 1<<30)
	part, err := one.part(f)
	must(t, err)
	defer part.Close()
	var calls atomic.Int32
	if _, err := two.Get(context.Background(), f, writes(data, &calls)); !errors.Is(err, errNotKept) {
		t.Errorf("err = %v", err)
	}
}

func TestAPartGoesOnWithAnotherRunner(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	f, data := fileOf("weights", 100_000)
	f.Prefix = []byte("header")
	k := newKeep(t, shared, 1<<30)
	broken := errors.New("the network is away")
	_, err := k.Get(context.Background(), f, func(out *os.File, have int64, _ hash.Hash) error {
		_, _ = out.Write(append([]byte("header"), data[:30_000]...))
		return broken
	})
	if !errors.Is(err, broken) {
		t.Fatal(err)
	}
	k.Close()
	k = newKeep(t, shared, 1<<30)
	_, err = k.Get(context.Background(), f, func(out *os.File, have int64, sum hash.Hash) error {
		if have != 30_006 {
			t.Errorf("have = %d", have)
		}
		_, err := io.MultiWriter(out, sum).Write(data[have-6:])
		return err
	})
	must(t, err)
	if !k.isWhole(f) {
		t.Error("it isn't whole")
	}
}

func TestOldFilesMakeRoomButNotThoseInUse(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	const size = 1 << 20
	var calls atomic.Int32
	add := func(k *fileKeep, name string) error {
		f, data := fileOf(name, size)
		must(t, k.Use([]string{f.ID}))
		_, err := k.Get(context.Background(), f, writes(data, &calls))
		return err
	}
	there := func(k *fileKeep, name string) bool {
		f, _ := fileOf(name, size)
		_, err := k.root.Lstat("files/" + f.ID)
		return err == nil
	}
	first := newKeep(t, shared, 3*size+size/2)
	must(t, add(first, "old"))
	must(t, add(first, "newer"))
	first.Close()
	past, _ := fileOf("old", size)
	must(t, os.Chtimes(filepath.Join(shared, keepFolder, "files", past.ID), time.Unix(1, 0), time.Unix(1, 0)))
	second := newKeep(t, shared, 3*size+size/2)
	must(t, add(second, "a"))
	must(t, add(second, "b"))
	if there(second, "old") || !there(second, "newer") {
		t.Error("the one unused for longest didn't make room")
	}
	must(t, add(second, "c"))
	if there(second, "newer") {
		t.Error("the other one is still there")
	}
	if err := add(second, "d"); !errors.Is(err, errNotKept) {
		t.Errorf("a fourth one: %v", err)
	}
	third := newKeep(t, shared, 3*size+size/2) // another job
	if err := add(third, "e"); !errors.Is(err, errNotKept) {
		t.Errorf("for another job: %v", err)
	}
	second.Close()
	third.relieve(2 * size)
	if used, _ := diskUse(shared); used > 2*size {
		t.Errorf("%d bytes are left", used)
	}
}

func TestAFileThatHasNoRoomComesToTheJobsOwnFolder(t *testing.T) {
	quickFiles(t)
	shared := t.TempDir()
	f := newFakeKrater(t)
	want := f.tinyModel(3)
	f.command = "true"
	cfg := onHost(t, f, &plainSandbox{}, nil)
	cfg.Keep = newKeep(t, shared, 10)
	if code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); code != 0 || err != nil {
		t.Fatalf("Run = %d, %v", code, err)
	}
	same(t, modelIn(t, cfg), want)
	if len(f.keptIn(t, shared)) != 0 {
		t.Error("something was kept")
	}
}

func TestNothingThatAJobPutsThereLeadsAnywhere(t *testing.T) {
	quickFiles(t)
	shared, outside := t.TempDir(), filepath.Join(t.TempDir(), "outside")
	must(t, os.WriteFile(outside, []byte("private"), 0o600))
	must(t, os.Symlink(filepath.Dir(outside), filepath.Join(shared, keepFolder)))
	k := newKeep(t, shared, 1<<30)
	if info, _ := os.Lstat(filepath.Join(shared, keepFolder)); !info.IsDir() {
		t.Fatal("the link stayed")
	}
	f, data := fileOf("weights", 1000)
	at := filepath.Join(shared, keepFolder, "files", f.ID)
	var calls atomic.Int32
	for _, name := range []string{at, at + ".part", at + ".sum"} {
		must(t, os.Symlink(outside, name))
	}
	if _, err := k.Get(context.Background(), f, writes(data, &calls)); err == nil && !k.isWhole(f) {
		t.Error("it says that a link is the file")
	}
	if got, _ := os.ReadFile(outside); string(got) != "private" {
		t.Errorf("the file outside has %q", got)
	}
}

// --- a cluster ---

func TestAClustersMachinesShareTheModelOut(t *testing.T) {
	quickFiles(t)
	c := newFakeCluster(3)
	c.fetches = true
	var want map[string]string
	var all []*memberRun
	for n := 1; n <= 3; n++ {
		all = append(all, c.start(t, n, "sleep 0.2", func(m *memberRun) { want = m.f.tinyModel(9) }))
	}
	total := map[string]int{}
	for _, m := range all {
		m.wait(t)
		if m.code != 0 || m.err != nil {
			t.Fatalf("Run = %d, %v\n%s", m.code, m.err, m.f.object("logs/attempt-1.log"))
		}
		same(t, modelIn(t, m.cfg), want)
		for _, r := range m.f.modelReads() {
			total[r]++
		}
		if n := len(m.f.modelReads()); n < 3 || n > 4 {
			t.Errorf("a machine read %d of the 10 files from storage", n)
		}
	}
	if len(total) != 10 {
		t.Errorf("%d files came from storage: %v", len(total), total)
	}
	for r, n := range total {
		if n != 1 {
			t.Errorf("%s came %d times", r, n)
		}
	}
}

func tensorFile(layer int, name, content string) (data []byte, header string) {
	header = fmt.Sprintf(`{"%s":{"dtype":"U8","shape":[%d],"data_offsets":[0,%d]}}`, name, len(content), len(content))
	return []byte(content), header
}

func TestASplitModelGivesEachMachineItsLayers(t *testing.T) {
	quickFiles(t)
	c := newFakeCluster(3)
	c.fetches = true
	var all []*memberRun
	for n := 1; n <= 3; n++ {
		all = append(all, c.start(t, n, "sleep 0.2; echo $KRATER_MODEL_LAYERS $KRATER_MODEL_PARTITION > $DIR/env", func(m *memberRun) {
			stored, pieces := []byte{}, []map[string]any{}
			add := func(layer any, name, content string) {
				data, header := tensorFile(0, name, content)
				pieces = append(pieces, map[string]any{"id": hexSum([]byte(name)), "file": "model-00001-of-00001.safetensors",
					"name": fmt.Sprintf("model-00001-of-00001.part%04d.safetensors", len(pieces)), "start": len(stored),
					"end": len(stored) + len(data), "header": header, "sha256": hexSum(data), "layer": layer})
				stored = append(stored, data...)
			}
			add(nil, "embed", strings.Repeat("e", 50))
			for n := range 6 {
				add(n, fmt.Sprintf("layers.%d.w", n), strings.Repeat(string(rune('a'+n)), 60))
			}
			for _, name := range []string{"config.json", "model.safetensors.index.json"} {
				m.f.objects["model/"+name] = []byte("{}")
				pieces = append(pieces, map[string]any{"id": hexSum([]byte(name)), "file": name, "name": name, "start": 0, "end": 2})
			}
			m.f.objects["model/model-00001-of-00001.safetensors"] = stored
			m.f.manifest = map[string]any{"version": 1, "pieces": pieces}
			m.f.model = map[string]any{"name": "acme/tiny", "partition": []int{2, 1, 3}}
		}))
	}
	want := []struct{ env, tensors string }{
		{"0-1 2,1,3", "[embed layers.0.w layers.1.w]"}, {"2-2 2,1,3", "[layers.2.w]"}, {"3-5 2,1,3", "[embed layers.3.w layers.4.w layers.5.w]"},
	}
	embeds := 0
	for i, m := range all {
		m.wait(t)
		if m.code != 0 || m.err != nil {
			t.Fatalf("Run = %d, %v\n%s", m.code, m.err, m.f.object("logs/attempt-1.log"))
		}
		files, tensors := modelIn(t, m.cfg), []string{}
		var index struct {
			Weights map[string]string `json:"weight_map"`
		}
		must(t, json.Unmarshal([]byte(files["model.safetensors.index.json"]), &index))
		for name, file := range index.Weights {
			data := files[file]
			n := int(binary.LittleEndian.Uint64([]byte(data[:8])))
			var header map[string]struct {
				Offsets [2]int `json:"data_offsets"`
			}
			must(t, json.Unmarshal([]byte(data[8:8+n]), &header))
			if at := header[name].Offsets; at[1] == 0 || len(data) != 8+n+at[1] {
				t.Errorf("%s has %d bytes, for %v", file, len(data), at)
			}
			tensors = append(tensors, name)
		}
		slices.Sort(tensors)
		if fmt.Sprint(tensors) != want[i].tensors || len(files) != len(tensors)+2 {
			t.Errorf("machine %d has %v in %d files", i+1, tensors, len(files))
		}
		if got := strings.TrimSpace(m.has("env")); got != want[i].env {
			t.Errorf("machine %d heard %q", i+1, got)
		}
		for _, r := range m.f.modelReads() {
			if strings.HasSuffix(r, " bytes=0-49") {
				embeds++
			}
		}
	}
	if embeds != 1 {
		t.Errorf("what two machines need came %d times from storage", embeds)
	}
}

func TestANewMachineGetsTheModelFromTheOthers(t *testing.T) {
	quickFiles(t)
	c := newFakeCluster(2)
	c.fetches = true
	var want map[string]string
	with := func(m *memberRun) { want = m.f.tinyModel(6) }
	one, two := c.start(t, 1, waits, with), c.start(t, 2, waits, with)
	eventually(t, "both commands run", func() bool { return one.box.starts() == 1 && two.box.starts() == 1 })
	two.stop <- StopRequest{Why: "lost", Interrupted: true}
	two.wait(t)
	c.nextRound(0)
	three := c.start(t, 2, "true", with)
	eventually(t, "the first machine starts again", func() bool { return one.box.starts() == 2 })
	one.finish(t)
	one.wait(t)
	three.wait(t)
	same(t, modelIn(t, three.cfg), want)
	if got := three.f.modelReads(); len(got) != 0 {
		t.Errorf("the new machine read %v from storage", got)
	}
	if got := one.f.modelReads(); len(got) > 4 {
		t.Errorf("the first one got the model again: %v", got)
	}
}

func TestAMachineGetsWhatNobodyBrings(t *testing.T) {
	quickFiles(t)
	content := []byte(strings.Repeat("x", 100))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(content))
	}))
	defer server.Close()
	l := newLoader(http.DefaultClient, nil, nil, &storedURLs{ask: func(context.Context) (map[string]string, error) {
		return map[string]string{"x": server.URL}, nil
	}}, "inputs")
	dir, files := t.TempDir(), []largeFile{}
	for n := range 4 {
		files = append(files, largeFile{ID: fmt.Sprint(n), Path: filepath.Join(dir, fmt.Sprint(n)), Stored: "x", End: 100, Needs: []int{1, 2}})
	}
	c := &fakeCluster{} // machine 2 has no links
	port := newRunnersPort(nil, &loopback{number: 1, cluster: c})
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	must(t, l.withOthers(ctx, port, 1, 2, files))
	if len(l.missing(files)) != 0 {
		t.Error("not all came")
	}
}

func TestAFileOnItsWayElsewhereIsNotFetchedTwiceWhenThatMachineMissesALook(t *testing.T) {
	quickFiles(t)
	content := []byte(strings.Repeat("x", 100))
	var stored, looks atomic.Int64
	storage := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		stored.Add(1)
		http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(content))
	}))
	defer storage.Close()
	// Machine 2 gets the file for a long time, and doesn't answer one look meanwhile.
	began := time.Now()
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Query().Get("id") != "":
			http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(content))
		case time.Since(began) > 4*filePatience:
			_, _ = w.Write([]byte(`{"here":["f"]}`))
		case time.Since(began) > 2*filePatience && looks.Add(1) <= 3:
			w.WriteHeader(http.StatusServiceUnavailable)
		default:
			_, _ = w.Write([]byte(`{"coming":["f"]}`))
		}
	}))
	defer other.Close()
	l := newLoader(http.DefaultClient, nil, nil, &storedURLs{ask: func(context.Context) (map[string]string, error) {
		return map[string]string{"x": storage.URL}, nil
	}}, "inputs")
	files := []largeFile{{ID: "f", Path: filepath.Join(t.TempDir(), "f"), Stored: "x", End: 100, Needs: []int{2, 1}}}
	c := &fakeCluster{ports: map[int]string{2: strings.TrimPrefix(other.URL, "http://")}}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	must(t, l.withOthers(ctx, newRunnersPort(nil, &loopback{number: 1, cluster: c}), 1, 2, files))
	if stored.Load() != 0 || len(l.missing(files)) != 0 {
		t.Errorf("it left storage %d times more", stored.Load())
	}
}
