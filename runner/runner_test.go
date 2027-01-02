package main

import (
	"bytes"
	"context"
	"crypto/md5"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

// fakeKrater serves the runner API and a presigned-URL "storage" from one test server.
type fakeKrater struct {
	t         *testing.T
	server    *httptest.Server
	token     string
	command   string
	resumed   bool
	partBytes int64
	stopAfter int // heartbeats before answering stop (0 = never)
	kind      string
	sshKeys   []string
	// The ssh_keys to answer heartbeat n (1-based) with; a nil entry, or n past the end, leaves the field out.
	beatKeys [][]string
	// With home set, each heartbeat records the authorized_keys the box had when it arrived.
	home     string
	keysSeen []string
	syncAt   int // answer sync on this heartbeat (0 = never)
	secrets  map[string]string
	refuse   string
	synced   int
	// The stored checkpoint ckpt.txt when the runner confirmed a save.
	ckptAtSync string
	// Storage answers 503 to this many PUTs before working, to stand in for a transient storage outage.
	storageFails int
	// Krater answers 503 to this many deletes before working.
	deleteFails int
	// What /start says of freeing the stored checkpoints that the job deleted.
	freesCheckpoints bool
	// Storage answers 503 to this many GETs before working.
	storageGetFails int
	// What Krater answers to a full shared folder: why the job ends, or blank (it goes on elsewhere). sharedStatus: another
	// status than 200, such as an older Krater's 404. sharedAsked counts the calls.
	sharedEnd    string
	sharedStatus int
	sharedAsked  int
	// The setup errors the runner reported with its exit.
	setupErrors []string
	// The job asked for project inputs; inputsGone: Krater refuses the list, as when they were deleted.
	inputs     bool
	inputsGone bool
	// A smoke test of this many seconds (0: an ordinary job).
	smokeSeconds int
	// The job's stop grace /start gives, in seconds (0: none).
	stopGraceSeconds int
	// Storage answers 503 to GETs of this key, as when it's briefly unreachable.
	unreadable string
	// The checkpoint (and workspace) and log sync intervals /start gives, in seconds (0: an hour, and the default).
	syncSeconds    int
	logSyncSeconds int
	// Answer 404 to the workspace save reports, as a Krater older than them does.
	noSaveReports bool
	// Called with each key storage stores a PUT under.
	onPut func(key string)
	// Each storage PUT waits this long first (outside the lock, so heartbeats still get through), as on a slow link.
	putDelay time.Duration
	// The first hangPuts storage PUTs hang until the runner gives up on them; the first breakPuts drop the connection.
	hangPuts  atomic.Int32
	breakPuts atomic.Int32
	// Called (under the lock) as each heartbeat arrives.
	onBeat func()
	// The stored workspace notes.txt when the runner confirmed a save.
	wsAtSync string
	// The lifecycle /start answers with (nil: none, as an older Krater).
	lifecycle map[string]any

	// What /start says of the job's model, and its manifest. Its files are the objects "model/<name>".
	model    map[string]any
	public   bool
	parts    func(partsAsk) (partsAnswer, bool)
	manifest map[string]any
	reads    []string // "<key> <range>" of each GET of storage

	mu         sync.Mutex
	objects    map[string][]byte // "area/name" -> content
	deleted    []string          // names the runner asked to delete
	batches    int               // upload-batch calls
	singles    int               // one-file upload calls
	multipart  map[string]map[int][]byte
	heartbeats []map[string]any
	exitCodes  []int
	// Whether each exit report said the smoke test's timer stopped the command.
	smokeStops []bool
	// What each heartbeat is answered about the job's limit (nil: nothing), and what each exit said about it.
	limit      func(beat int) map[string]any
	slowBeat   int // this heartbeat is answered only after a second and a half
	limitStops []string
	// What each exit report said isn't stored, as JSON; "null" for a report without it.
	unsaved []string
	starts  int
	// The bodies of the workspace save reports, and how many of them were answered 404.
	saves       []map[string]any
	saveFails   []map[string]any
	saveReports int
	// A job that may have a shell: the session that each heartbeat names now, and what was said of those that ended. The
	// runner's connections to the gateway come out of shellIn, by their tickets.
	shell     bool
	session   map[string]any
	shellEnds []map[string]any
	shellIn   chan shellVisit
	// The metrics batches (records in each) and exit reports, in the order they came.
	calls []string
}

func newFakeKrater(t *testing.T) *fakeKrater {
	f := &fakeKrater{t: t, token: "tok", partBytes: 64 << 20, objects: map[string][]byte{}, multipart: map[string]map[int][]byte{}}
	f.server = httptest.NewServer(http.HandlerFunc(f.handle))
	t.Cleanup(f.server.Close)
	return f
}

func (f *fakeKrater) cfg(t *testing.T) Config {
	dir := t.TempDir()
	return Config{
		RunnerURL:     f.server.URL,
		Token:         f.token,
		CheckpointDir: filepath.Join(dir, "checkpoints"),
		OutputDir:     filepath.Join(dir, "outputs"),
		InputDir:      filepath.Join(dir, "inputs"),
		LogDir:        filepath.Join(dir, "logs"),
	}
}

func (f *fakeKrater) writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

func (f *fakeKrater) handle(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodPut && strings.HasPrefix(r.URL.Path, "/storage/") && !f.slowPut(w, r) {
		return
	}
	if r.URL.Path == shellPath {
		f.gateway(w, r)
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	path := r.URL.Path
	if strings.HasPrefix(path, "/storage/") {
		f.storage(w, r, strings.TrimPrefix(path, "/storage/"))
		return
	}
	if r.Header.Get("Authorization") != "Bearer "+f.token {
		w.WriteHeader(http.StatusForbidden)
		f.writeJSON(w, map[string]string{"error": "bad token"})
		return
	}
	var body map[string]any
	_ = json.NewDecoder(r.Body).Decode(&body)
	switch {
	case path == "/runner/v1/start":
		f.starts++
		kind := f.kind
		if kind == "" {
			kind = "job"
		}
		syncSeconds := f.syncSeconds
		if syncSeconds == 0 {
			syncSeconds = 3600
		}
		answer := map[string]any{"job_id": "j1", "attempt": 1, "resumed": f.resumed, "command": f.command,
			"kind": kind, "ssh_keys": f.sshKeys, "heartbeat_seconds": 1, "checkpoint_sync_seconds": syncSeconds,
			"log_sync_seconds": f.logSyncSeconds, "secrets": f.secrets, "inputs": f.inputs,
			"smoke_seconds": f.smokeSeconds, "lifecycle": f.lifecycle, "stop_grace_seconds": f.stopGraceSeconds,
			"frees_checkpoints": f.freesCheckpoints}
		if f.model != nil {
			answer["model"] = f.model
		}
		if f.shell {
			answer["shell"] = map[string]any{"offered": true}
		}
		f.writeJSON(w, answer)
	case path == "/runner/v1/model/parts":
		first, _ := body["first"].(float64)
		file, _ := body["file"].(string)
		answer, ok := f.parts(partsAsk{file, int64(first)})
		if !ok {
			w.WriteHeader(http.StatusUnprocessableEntity)
		}
		f.writeJSON(w, answer)
	case path == "/runner/v1/model":
		urls := map[string]string{}
		for key := range f.objects {
			if name, ok := strings.CutPrefix(key, "model/"); ok {
				urls[name] = f.server.URL + "/storage/" + key
			}
		}
		data, _ := json.Marshal(f.manifest)
		f.objects["manifest.json"] = data
		f.writeJSON(w, map[string]any{"manifest": f.server.URL + "/storage/manifest.json", "files": urls, "public": f.public})
	case path == "/runner/v1/heartbeat":
		f.heartbeats = append(f.heartbeats, body)
		if f.onBeat != nil {
			f.onBeat()
		}
		n := len(f.heartbeats)
		if n == f.slowBeat {
			time.Sleep(1500 * time.Millisecond)
		}
		if f.home != "" {
			seen, _ := os.ReadFile(filepath.Join(f.home, ".ssh", "authorized_keys"))
			f.keysSeen = append(f.keysSeen, string(seen))
		}
		reply := map[string]any{
			"stop": f.stopAfter > 0 && n >= f.stopAfter,
			"sync": f.syncAt > 0 && n == f.syncAt,
			"limit": func() any {
				if f.limit == nil {
					return nil
				}
				return f.limit(n)
			}(),
		}
		if n <= len(f.beatKeys) && f.beatKeys[n-1] != nil {
			reply["ssh_keys"] = f.beatKeys[n-1]
		}
		if f.shell {
			reply["shell"] = map[string]any{"session": f.session}
		}
		f.writeJSON(w, reply)
	case path == "/runner/v1/shell/ended":
		f.shellEnds = append(f.shellEnds, body)
		if f.session != nil && f.session["id"] == body["session"] {
			f.session = nil
		}
		f.writeJSON(w, map[string]any{"ok": true})
	case path == "/runner/v1/synced":
		f.synced++
		f.ckptAtSync = string(f.objects["checkpoints/ckpt.txt"])
		f.wsAtSync = string(f.objects["workspace/notes.txt"])
		f.writeJSON(w, map[string]any{"ok": true})
	case path == "/runner/v1/workspace/saved" || path == "/runner/v1/workspace/save-failed":
		f.saveReports++
		if f.noSaveReports {
			w.WriteHeader(http.StatusNotFound)
			f.writeJSON(w, map[string]any{"detail": "Not Found"})
			return
		}
		if strings.HasSuffix(path, "/saved") {
			f.saves = append(f.saves, body)
		} else {
			f.saveFails = append(f.saveFails, body)
		}
		f.writeJSON(w, map[string]any{"ok": true})
	case path == "/runner/v1/metrics":
		records, _ := body["records"].([]any)
		f.calls = append(f.calls, fmt.Sprintf("metrics:%d", len(records)))
		f.writeJSON(w, map[string]any{"stored": len(records)})
	case path == "/runner/v1/shared-full":
		f.sharedAsked++
		if f.sharedStatus != 0 {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(f.sharedStatus)
			f.writeJSON(w, map[string]string{"detail": "Not Found"})
			return
		}
		f.writeJSON(w, map[string]any{"end": f.sharedEnd})
	case path == "/runner/v1/exit":
		f.calls = append(f.calls, "exit")
		f.exitCodes = append(f.exitCodes, int(body["exit_code"].(float64)))
		f.smokeStops = append(f.smokeStops, body["smoke_stopped"] == true)
		unsaved, _ := json.Marshal(body["unsaved"])
		f.unsaved = append(f.unsaved, string(unsaved))
		if body["limit_stopped"] == true {
			f.limitStops = append(f.limitStops, fmt.Sprintf("saved %v", body["saved"]))
		}
		if why, ok := body["setup_error"].(string); ok {
			f.setupErrors = append(f.setupErrors, why)
		}
		f.writeJSON(w, map[string]any{"state": "done"})
	case strings.HasSuffix(path, "/list"):
		area := strings.Split(path, "/")[4]
		if area == "inputs" && f.inputsGone {
			w.WriteHeader(http.StatusUnprocessableEntity)
			f.writeJSON(w, map[string]any{"error": "The job's inputs data/ are no longer stored."})
			return
		}
		files := []map[string]any{}
		for key, data := range f.objects {
			if strings.HasPrefix(key, area+"/") {
				name := strings.TrimPrefix(key, area+"/")
				files = append(files, map[string]any{"name": name, "size": len(data), "url": f.server.URL + "/storage/" + key,
					"version": fmt.Sprintf("%x", sha256.Sum256(append([]byte(key), data...)))})
			}
		}
		f.writeJSON(w, map[string]any{"files": files})
	case strings.HasSuffix(path, "/upload-batch"):
		f.batches++
		area := strings.Split(path, "/")[4]
		uploads := []map[string]any{}
		for _, item := range body["files"].([]any) {
			file := item.(map[string]any)
			uploads = append(uploads, f.beginUpload(area, file["name"].(string), int64(file["size"].(float64))))
		}
		f.writeJSON(w, map[string]any{"uploads": uploads})
	case strings.HasSuffix(path, "/upload"):
		f.singles++
		up := f.beginUpload(strings.Split(path, "/")[4], body["name"].(string), int64(body["size"].(float64)))
		if up["error"] != nil {
			w.WriteHeader(http.StatusUnprocessableEntity)
		}
		f.writeJSON(w, up)
	case strings.HasSuffix(path, "/delete"):
		if f.deleteFails > 0 {
			f.deleteFails--
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		area := strings.Split(path, "/")[4]
		for _, name := range body["names"].([]any) {
			f.deleted = append(f.deleted, name.(string))
			delete(f.objects, area+"/"+name.(string))
		}
		f.writeJSON(w, map[string]any{"ok": true})
	case strings.HasSuffix(path, "/complete"):
		area := strings.Split(path, "/")[4]
		uploadID := body["upload_id"].(string)
		parts := f.multipart[uploadID]
		var numbers []int
		for n := range parts {
			numbers = append(numbers, n)
		}
		sort.Ints(numbers)
		etags := body["etags"].([]any)
		var data []byte
		for i, n := range numbers {
			sum := md5.Sum(parts[n])
			if etags[i].(string) != `"`+hex.EncodeToString(sum[:])+`"` {
				f.t.Errorf("part %d ETag mismatch", n)
			}
			data = append(data, parts[n]...)
		}
		f.objects[area+"/"+body["name"].(string)] = data
		delete(f.multipart, uploadID)
		f.writeJSON(w, map[string]any{"ok": true})
	default:
		http.NotFound(w, r)
	}
}

// slowPut plays a slow, hanging or breaking storage link for a PUT; false when the request got no answer.
func (f *fakeKrater) slowPut(w http.ResponseWriter, r *http.Request) bool {
	if f.hangPuts.Add(-1) >= 0 {
		// Take the body, then never answer: the server notices the runner abandoning it only once the body is read.
		_, _ = io.Copy(io.Discard, r.Body)
		<-r.Context().Done()
		return false
	}
	if f.breakPuts.Add(-1) >= 0 {
		_, _ = io.CopyN(io.Discard, r.Body, 1)
		conn, _, err := w.(http.Hijacker).Hijack()
		if err != nil {
			f.t.Error(err)
			return false
		}
		conn.Close()
		return false
	}
	time.Sleep(f.putDelay)
	return true
}

// beginUpload is Krater's answer for one file: a URL, a multipart upload, or a refusal (f.refuse).
func (f *fakeKrater) beginUpload(area, name string, size int64) map[string]any {
	if name == f.refuse {
		return map[string]any{"name": name, "error": "quota", "full": true}
	}
	if strings.Contains(name, "(") {
		return map[string]any{"name": name, "error": "a bad name"}
	}
	key := area + "/" + name
	if size <= f.partBytes {
		return map[string]any{"name": name, "url": f.server.URL + "/storage/" + key}
	}
	uploadID := fmt.Sprintf("u%d", len(f.multipart)+1)
	f.multipart[uploadID] = map[int][]byte{}
	parts := []string{}
	for n := int64(1); (n-1)*f.partBytes < size; n++ {
		parts = append(parts, fmt.Sprintf("%s/storage/part/%s/%d", f.server.URL, uploadID, n))
	}
	return map[string]any{"name": name, "upload_id": uploadID, "part_bytes": f.partBytes, "parts": parts}
}

func (f *fakeKrater) storage(w http.ResponseWriter, r *http.Request, key string) {
	if r.Header.Get("Authorization") != "" {
		f.t.Errorf("storage request carried an Authorization header")
	}
	switch r.Method {
	case http.MethodGet:
		if f.storageGetFails > 0 {
			f.storageGetFails--
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		if key == f.unreadable {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		data, ok := f.objects[key]
		if !ok {
			http.NotFound(w, r)
			return
		}
		f.reads = append(f.reads, key+" "+r.Header.Get("Range"))
		if r.Header.Get("Range") != "" {
			http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(data))
			return
		}
		_, _ = w.Write(data)
	case http.MethodPut:
		data, _ := io.ReadAll(r.Body)
		if f.storageFails > 0 {
			f.storageFails--
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		if strings.HasPrefix(key, "part/") {
			bits := strings.Split(key, "/")
			var n int
			fmt.Sscan(bits[2], &n)
			f.multipart[bits[1]][n] = data
		} else {
			f.objects[key] = data
			if f.onPut != nil {
				f.onPut(key)
			}
		}
		sum := md5.Sum(data)
		w.Header().Set("ETag", `"`+hex.EncodeToString(sum[:])+`"`)
	}
}

func noGPU() (float64, bool) { return 0, false }

func TestRunReportsTheExitCodeAndUploadsCheckpointsAndOutputs(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `echo step > "$KRATER_CHECKPOINT_DIR/ckpt.txt"; mkdir -p "$KRATER_OUTPUT_DIR/eval"; ` +
		`echo 0.93 > "$KRATER_OUTPUT_DIR/eval/score.txt"; test "$KRATER_RESUMED" = 0; exit 3`
	cfg := f.cfg(t)

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 3 {
		t.Fatalf("Run = %d, %v; want 3, nil", code, err)
	}
	if fmt.Sprint(f.exitCodes) != "[3]" {
		t.Errorf("exit codes reported: %v", f.exitCodes)
	}
	if string(f.objects["checkpoints/ckpt.txt"]) != "step\n" || string(f.objects["outputs/eval/score.txt"]) != "0.93\n" {
		t.Errorf("objects: %v", keys(f.objects))
	}
}

func TestAJobAskedToSaveUploadsItsCheckpointsBeforeConfirming(t *testing.T) {
	// A regular stop of all compute: Krater asks for the checkpoints while the command runs, then ends the job.
	f := newFakeKrater(t)
	f.command = `echo step-7 > "$KRATER_CHECKPOINT_DIR/ckpt.txt"; sleep 30`
	f.syncAt = 2
	f.stopAfter = 4
	cfg := f.cfg(t)

	if _, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil {
		t.Fatalf("Run: %v", err)
	}
	if f.synced != 1 || f.ckptAtSync != "step-7\n" {
		t.Errorf("synced %d with checkpoint %q; want one save of step-7", f.synced, f.ckptAtSync)
	}
}

func TestRunRestoresCheckpointsAndSaysItResumed(t *testing.T) {
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/model/step-100.pt"] = []byte("weights")
	f.command = `test "$KRATER_RESUMED" = 1 && test "$(cat "$KRATER_CHECKPOINT_DIR/model/step-100.pt")" = weights`
	cfg := f.cfg(t)

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0, nil", code, err)
	}
}

func TestBigFilesGoUpInParts(t *testing.T) {
	f := newFakeKrater(t)
	f.partBytes = 10
	cfg := f.cfg(t)
	os.MkdirAll(cfg.CheckpointDir, 0o755)
	content := strings.Repeat("0123456789", 3) + "xyz" // 33 bytes: 4 parts
	os.WriteFile(filepath.Join(cfg.CheckpointDir, "big.bin"), []byte(content), 0o644)
	os.WriteFile(filepath.Join(cfg.CheckpointDir, "half-written.pt.tmp"), []byte("x"), 0o644)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", cfg.CheckpointDir, http.DefaultClient)

	n, err := s.Push(context.Background())

	if err != nil || n != 1 {
		t.Fatalf("Push = %d, %v; want 1, nil", n, err)
	}
	if string(f.objects["checkpoints/big.bin"]) != content {
		t.Errorf("stored %q", f.objects["checkpoints/big.bin"])
	}
	// Unchanged files aren't uploaded again.
	if n, _ := s.Push(context.Background()); n != 0 {
		t.Errorf("second push uploaded %d files", n)
	}
}

func TestKraterCanStopTheJob(t *testing.T) {
	f := newFakeKrater(t)
	f.stopAfter = 2
	f.command = "sleep 60"
	cfg := f.cfg(t)
	start := time.Now()

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, func() (float64, bool) { return 87, true })

	if err != nil {
		t.Fatal(err)
	}
	if code != 128+15 {
		t.Errorf("exit code %d, want SIGTERM's 143", code)
	}
	if time.Since(start) > 20*time.Second {
		t.Errorf("stopping took %s", time.Since(start))
	}
	if f.heartbeats[0]["gpu_util"] != 87.0 {
		t.Errorf("heartbeat: %v", f.heartbeats[0])
	}
}

func TestTheRunnerReportsWhileItSavesTheLastFiles(t *testing.T) {
	f := newFakeKrater(t) // it asks for a heartbeat every second
	f.putDelay = 2500 * time.Millisecond
	f.command = `echo result > "$KRATER_OUTPUT_DIR/model.bin"`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	saving := 0
	for _, beat := range f.heartbeats {
		if beat["phase"] == "saving" {
			saving++
			if _, ok := beat["gpu_util"]; ok {
				t.Errorf("the command is over, so its GPU use says nothing: %v", beat)
			}
		}
	}
	if saving < 2 {
		t.Errorf("%d heartbeats during the last uploads, want one a second: %v", saving, f.heartbeats)
	}
	if string(f.objects["outputs/model.bin"]) != "result\n" {
		t.Errorf("stored %v", f.objects)
	}
}

func TestASmokeTestStopsTheCommandWhenItsTimeIsUpAndSaysSo(t *testing.T) {
	f := newFakeKrater(t)
	f.smokeSeconds = 1
	f.command = `test "$KRATER_SMOKE" = 1 || exit 9; echo started > "$KRATER_OUTPUT_DIR/started.txt"; sleep 60`
	start := time.Now()

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 128+15 {
		t.Fatalf("Run = %d, %v; want SIGTERM's 143", code, err)
	}
	if time.Since(start) > 20*time.Second {
		t.Errorf("the smoke test took %s to stop", time.Since(start))
	}
	if fmt.Sprint(f.exitCodes, f.smokeStops) != "[143] [true]" {
		t.Errorf("exit reports %v, smoke stopped %v; want one smoke stop", f.exitCodes, f.smokeStops)
	}
	if string(f.objects["outputs/started.txt"]) != "started\n" {
		t.Errorf("the outputs weren't saved after the stop: %v", keys(f.objects))
	}
}

func TestASmokeTestThatFailsSoonerReportsItsOwnExit(t *testing.T) {
	f := newFakeKrater(t)
	f.smokeSeconds = 30
	f.command = "exit 4"

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 4 {
		t.Fatalf("Run = %d, %v; want 4", code, err)
	}
	if fmt.Sprint(f.exitCodes, f.smokeStops) != "[4] [false]" {
		t.Errorf("exit reports %v, smoke stopped %v; want the command's own 4", f.exitCodes, f.smokeStops)
	}
}

func TestAnOrdinaryJobHasNoSmokeVariable(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `test -z "$KRATER_SMOKE"`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0: KRATER_SMOKE was set", code, err)
	}
}

func TestPythonOutputIsUnbufferedUnlessTheImageSaysOtherwise(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `test "$PYTHONUNBUFFERED" = 1`
	if code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0: PYTHONUNBUFFERED wasn't 1", code, err)
	}

	t.Setenv("PYTHONUNBUFFERED", "")
	g := newFakeKrater(t)
	g.command = `test -z "$PYTHONUNBUFFERED"`
	if code, err := Run(context.Background(), g.cfg(t), http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0: the image's own PYTHONUNBUFFERED was replaced", code, err)
	}
}

func TestADeniedTokenGivesUpAtOnce(t *testing.T) {
	f := newFakeKrater(t)
	cfg := f.cfg(t)
	cfg.Token = "wrong"

	_, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err == nil || !strings.Contains(err.Error(), "refused") {
		t.Fatalf("err = %v", err)
	}
}

func TestStoredNamesCannotEscapeTheDirectory(t *testing.T) {
	s := NewSyncer(nil, "checkpoints", "/krater/checkpoints", nil)
	for _, name := range []string{"../x", "a/../../x", "/etc/passwd", ".."} {
		if _, err := s.localPath(name); err == nil {
			t.Errorf("%q was allowed", name)
		}
	}
	if p, err := s.localPath("a/b.pt"); err != nil || p != filepath.Join("/krater/checkpoints", "a", "b.pt") {
		t.Errorf("a/b.pt -> %q, %v", p, err)
	}
}

func TestMeanOfNvidiaSMILines(t *testing.T) {
	if v, ok := meanOfLines("90\n70\n"); !ok || v != 80 {
		t.Errorf("got %v %v", v, ok)
	}
	if _, ok := meanOfLines("[N/A]\n"); ok {
		t.Error("N/A parsed")
	}
}

func keys(m map[string][]byte) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func TestABoxInstallsKeysCountsSessionsAndSavesItsWorkspaceWhenAsked(t *testing.T) {
	f := newFakeKrater(t)
	f.kind = "box"
	f.sshKeys = []string{"ssh-ed25519 AAAAC3Nza", "evil\nssh-rsa injected", "ssh-ed25519 AAAA with-comment"}
	f.syncAt = 2
	f.objects["workspace/notes.txt"] = []byte("old notes")
	cfg := f.cfg(t)
	cfg.Home = t.TempDir()
	cfg.WorkspaceDir = t.TempDir()
	cfg.ProcNet = t.TempDir()
	// One established SSH session (local port 22 = 0x0016, state 01) and one listening socket.
	os.WriteFile(filepath.Join(cfg.ProcNet, "tcp"), []byte(
		"  sl  local_address rem_address   st\n"+
			"   0: 00000000:0016 00000000:0000 0A\n"+
			"   1: 0100007F:0016 0200007F:D431 01\n"), 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), 3500*time.Millisecond)
	defer cancel()
	go func() {
		// The member edits a file while the box runs.
		time.Sleep(500 * time.Millisecond)
		os.WriteFile(filepath.Join(cfg.WorkspaceDir, "notes.txt"), []byte("new notes"), 0o644)
	}()

	code, err := Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	keys, _ := os.ReadFile(filepath.Join(cfg.Home, ".ssh", "authorized_keys"))
	if string(keys) != "ssh-ed25519 AAAAC3Nza\n" {
		t.Errorf("authorized_keys = %q", keys)
	}
	info, _ := os.Stat(filepath.Join(cfg.Home, ".ssh", "authorized_keys"))
	if info.Mode().Perm() != 0o600 {
		t.Errorf("authorized_keys mode %v", info.Mode().Perm())
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.heartbeats[0]["sessions"] != 1.0 {
		t.Errorf("first heartbeat %v", f.heartbeats[0])
	}
	if f.synced != 1 || string(f.objects["workspace/notes.txt"]) != "new notes" {
		t.Errorf("synced %d, workspace %q", f.synced, f.objects["workspace/notes.txt"])
	}
}

func TestABoxAppliesTheKeyListEachHeartbeatCarries(t *testing.T) {
	f := newFakeKrater(t)
	f.kind = "box"
	f.sshKeys = []string{"ssh-ed25519 OWNER"}
	f.beatKeys = [][]string{
		{"ssh-ed25519 OWNER", "ssh-ed25519 ADMIN"}, // an admin gets access
		nil,                   // a reply without the field leaves the file alone
		{"ssh-ed25519 OWNER"}, // the access ends
		{},                    // an empty list empties it
	}
	cfg := f.cfg(t)
	cfg.Home = t.TempDir()
	cfg.WorkspaceDir = t.TempDir()
	cfg.ProcNet = t.TempDir()
	f.home = cfg.Home
	ctx, cancel := context.WithTimeout(context.Background(), 5500*time.Millisecond)
	defer cancel()

	if code, err := Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}

	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.keysSeen) < 5 {
		t.Fatalf("only %d heartbeats", len(f.keysSeen))
	}
	want := []string{
		"ssh-ed25519 OWNER\n",
		"ssh-ed25519 OWNER\nssh-ed25519 ADMIN\n",
		"ssh-ed25519 OWNER\nssh-ed25519 ADMIN\n",
		"ssh-ed25519 OWNER\n",
		"\n",
	}
	for i, w := range want {
		if f.keysSeen[i] != w {
			t.Errorf("before heartbeat %d authorized_keys = %q, want %q", i+1, f.keysSeen[i], w)
		}
	}
	if f.heartbeats[0]["key_updates"] != true {
		t.Errorf("a box heartbeat should say it takes key updates: %v", f.heartbeats[0])
	}
}

func TestOneRefusedFileDoesNotStopTheOthers(t *testing.T) {
	f := newFakeKrater(t)
	cfg := f.cfg(t)
	os.MkdirAll(cfg.CheckpointDir, 0o755)
	os.WriteFile(filepath.Join(cfg.CheckpointDir, "a.pt"), []byte("a"), 0o644)
	os.WriteFile(filepath.Join(cfg.CheckpointDir, "b.pt"), []byte("b"), 0o644)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", cfg.CheckpointDir, http.DefaultClient)
	f.refuse = "a.pt"

	n, err := s.Push(context.Background())

	if n != 1 || err == nil || string(f.objects["checkpoints/b.pt"]) != "b" {
		t.Errorf("Push = %d, %v; objects %v", n, err, keys(f.objects))
	}
}

func TestACancelledPushDoesNotLogAFailedUpload(t *testing.T) {
	// The command's end cancels a periodic log sync mid-upload; the final push uploads it again, so the log mustn't
	// claim an upload failed.
	f := newFakeKrater(t)
	cfg := f.cfg(t)
	os.MkdirAll(cfg.CheckpointDir, 0o755)
	os.WriteFile(filepath.Join(cfg.CheckpointDir, "a.pt"), []byte("a"), 0o644)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", cfg.CheckpointDir, http.DefaultClient)
	var logged strings.Builder
	log.SetOutput(&logged)
	defer log.SetOutput(os.Stderr)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	n, err := s.Push(ctx)

	if n != 0 || err == nil {
		t.Errorf("Push = %d, %v; want nothing pushed and an error", n, err)
	}
	if strings.Contains(logged.String(), "failed") {
		t.Errorf("log: %s", logged.String())
	}
	// Uncancelled, the same file goes up.
	if n, err := s.Push(context.Background()); n != 1 || err != nil {
		t.Errorf("Push after = %d, %v; want 1, nil", n, err)
	}
}

func TestAJobGetsTheProjectSecretsInItsEnvironmentAndTheLogNeverShowsThem(t *testing.T) {
	f := newFakeKrater(t)
	f.secrets = map[string]string{"HF_TOKEN": "hf_s3cret", "KRATER_JOB_TOKEN": "spoofed", "bad-name": "x"}
	f.command = `test "$HF_TOKEN" = hf_s3cret && test "$KRATER_JOB_TOKEN" != spoofed && test -z "$(env | grep bad-name)"`
	var logged strings.Builder
	log.SetOutput(&logged)
	defer log.SetOutput(os.Stderr)

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0: the command didn't see the secret as expected", code, err)
	}
	if strings.Contains(logged.String(), "hf_s3cret") {
		t.Errorf("a secret value reached the runner's log")
	}
	if !strings.Contains(logged.String(), "1 project secrets") {
		t.Errorf("log: %s", logged.String())
	}
}

func TestABoxGetsAShellProfileWithItsSecrets(t *testing.T) {
	path := filepath.Join(t.TempDir(), "profile.d", "krater-secrets.sh")
	value := `it's "quoted" $HOME`

	if err := writeSecretsProfile(path, map[string]string{"HF_TOKEN": value}); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0o600 {
		t.Fatalf("profile: %v, mode %v", err, info.Mode())
	}
	out, err := exec.Command("sh", "-c", `. "$1"; printf %s "$HF_TOKEN"`, "sh", path).Output()
	if err != nil || string(out) != value {
		t.Errorf("sourced value = %q, %v; want %q", out, err, value)
	}
	// No secrets left (one was deleted): the file goes.
	if err := writeSecretsProfile(path, nil); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Errorf("the profile is still there: %v", err)
	}
}

func TestANonRootImageGetsItsDirectoriesUnderTmp(t *testing.T) {
	if os.Geteuid() == 0 {
		t.Skip("root can create anything; run as a non-root user to check the fallback")
	}
	locked := filepath.Join(t.TempDir(), "locked")
	os.Mkdir(locked, 0o500)
	base := t.TempDir()

	dir, err := usableDir(filepath.Join(locked, "checkpoints"), base)

	if err != nil || dir != filepath.Join(base, "krater", "checkpoints") {
		t.Fatalf("usableDir = %q, %v", dir, err)
	}
	if _, err := os.Stat(dir); err != nil {
		t.Errorf("not created: %v", err)
	}
}

func TestAJobsOutputIsSavedForItsTeam(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `echo to stdout; echo to stderr >&2; exit 4`

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 4 {
		t.Fatalf("Run = %d, %v; want 4", code, err)
	}
	saved := string(f.objects["logs/attempt-1.log"])
	for _, want := range []string{"to stdout\n", "to stderr\n", "the command exited with code 4"} {
		if !strings.Contains(saved, want) {
			t.Errorf("the saved log lacks %q:\n%s", want, saved)
		}
	}
}

func TestTheSavedOutputStopsAtItsCap(t *testing.T) {
	dir := t.TempDir()
	out, err := newLogFile(dir, 2, 10)
	if err != nil {
		t.Fatal(err)
	}
	for _, chunk := range []string{"12345", "67890abc", "more"} {
		if n, err := out.Write([]byte(chunk)); n != len(chunk) || err != nil {
			t.Fatalf("Write(%q) = %d, %v: a full log must still accept writes", chunk, n, err)
		}
	}
	_ = out.Close()
	saved, _ := os.ReadFile(filepath.Join(dir, "attempt-2.log"))
	if !strings.HasPrefix(string(saved), "1234567890\n[krater: the output passed") || strings.Contains(string(saved), "more") {
		t.Errorf("saved %q", saved)
	}
}

func TestARestartOnTheSameMachineKeepsTheLogFromBeforeIt(t *testing.T) {
	// An outbid pause: Vast restarts the container, and the runner opens the same attempt's log again.
	dir := t.TempDir()
	first, err := newLogFile(dir, 3, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = first.Write([]byte("step 100 before the pause\n"))
	_ = first.Close()

	again, err := newLogFile(dir, 3, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = again.Write([]byte("step 100 resumed\n"))
	_ = again.Close()

	saved, _ := os.ReadFile(filepath.Join(dir, "attempt-3.log"))
	text := string(saved)
	before, marker, after := strings.Index(text, "before the pause"), strings.Index(text, "the runner started again"),
		strings.Index(text, "resumed")
	if before < 0 || marker < before || after < marker {
		t.Errorf("the log should keep the first run, then the restart line, then the second run:\n%s", text)
	}
}

func TestARestartCountsTheEarlierOutputTowardsTheCap(t *testing.T) {
	dir := t.TempDir()
	first, _ := newLogFile(dir, 2, 10)
	_, _ = first.Write([]byte("1234567890abc"))
	_ = first.Close()

	again, _ := newLogFile(dir, 2, 10)
	_, _ = again.Write([]byte("more"))
	_ = again.Close()

	saved, _ := os.ReadFile(filepath.Join(dir, "attempt-2.log"))
	if strings.Contains(string(saved), "more") || strings.Count(string(saved), "the output passed") != 1 {
		t.Errorf("a full log stays full across a restart: %q", saved)
	}
}

// quickRetries makes the runner's retry windows short enough for a test.
func quickRetries(t *testing.T, window time.Duration) {
	oldFirst, oldBox, oldFinal, oldPatience := retryFirstWait, boxSaveWindow, finalPushWindow, finalPushPatience
	retryFirstWait, boxSaveWindow, finalPushWindow, finalPushPatience = 5*time.Millisecond, window, window, window
	t.Cleanup(func() {
		retryFirstWait, boxSaveWindow, finalPushWindow, finalPushPatience = oldFirst, oldBox, oldFinal, oldPatience
	})
}

// runSyncingBox runs a box that is asked to sync on its second heartbeat, with `fails` storage outages first.
func runSyncingBox(t *testing.T, f *fakeKrater, fails int) {
	f.kind = "box"
	f.syncAt = 2
	f.storageFails = fails
	cfg := f.cfg(t)
	cfg.Home, cfg.WorkspaceDir, cfg.ProcNet = t.TempDir(), t.TempDir(), t.TempDir()
	os.WriteFile(filepath.Join(cfg.WorkspaceDir, "notes.txt"), []byte("notes"), 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), 3500*time.Millisecond)
	defer cancel()
	if _, err := Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil {
		t.Fatal(err)
	}
}

func TestABoxDoesNotConfirmASaveThatFailed(t *testing.T) {
	quickRetries(t, 50*time.Millisecond)
	f := newFakeKrater(t)

	runSyncingBox(t, f, 1000)

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.synced != 0 || len(f.objects) != 0 {
		t.Errorf("synced %d, objects %v: Krater must not be told /workspace was saved", f.synced, keys(f.objects))
	}
}

func TestABoxRetriesATransientSaveFailureBeforeConfirming(t *testing.T) {
	quickRetries(t, 5*time.Second)
	f := newFakeKrater(t)

	runSyncingBox(t, f, 2)

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.synced != 1 || string(f.objects["workspace/notes.txt"]) != "notes" {
		t.Errorf("synced %d, objects %v", f.synced, keys(f.objects))
	}
}

func runFinishingJob(t *testing.T, f *fakeKrater, fails int) (int, error, string) {
	f.command = `echo 0.93 > "$KRATER_OUTPUT_DIR/score.txt"`
	f.storageFails = fails
	var logged bytes.Buffer
	previous := log.Writer()
	log.SetOutput(&logged)
	defer log.SetOutput(previous)
	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)
	return code, err, logged.String()
}

func TestTheFinalUploadRetriesATransientStorageError(t *testing.T) {
	quickRetries(t, 5*time.Second)
	f := newFakeKrater(t)

	code, err, logged := runFinishingJob(t, f, 2)

	if err != nil || code != 0 || fmt.Sprint(f.exitCodes) != "[0]" {
		t.Fatalf("Run = %d, %v; exits %v", code, err, f.exitCodes)
	}
	if string(f.objects["outputs/score.txt"]) != "0.93\n" {
		t.Errorf("objects: %v", keys(f.objects))
	}
	if strings.Contains(logged, "NOT fully saved") {
		t.Errorf("warned although the upload worked:\n%s", logged)
	}
	if fmt.Sprint(f.unsaved) != "[[]]" {
		t.Errorf("Krater was told %v; want an empty list, which says that all is stored", f.unsaved)
	}
}

func TestAFinalUploadThatKeepsFailingStillReportsTheExitButSaysSo(t *testing.T) {
	quickRetries(t, 100*time.Millisecond)
	f := newFakeKrater(t)

	code, err, logged := runFinishingJob(t, f, 100000)

	if err != nil || code != 0 || fmt.Sprint(f.exitCodes) != "[0]" {
		t.Fatalf("Run = %d, %v; exits %v: the exit must still be reported", code, err, f.exitCodes)
	}
	if !strings.Contains(logged, "outputs FAILED") || !strings.Contains(logged, "NOT fully saved") {
		t.Errorf("the lost outputs weren't logged:\n%s", logged)
	}
	// The log is lost too here, so the exit report is all that Krater hears of it. The checkpoints had nothing to save.
	if got := strings.Join(f.unsaved, ""); got != `[{"area":"outputs","bytes":5,"files":1},{"area":"logs"}]` {
		t.Errorf("Krater was told %s", got)
	}
}

// Storage breaks while the command runs: what went up before counts as stored, what changed since doesn't.
func TestTheExitReportCountsOnlyWhatIsntStored(t *testing.T) {
	quickRetries(t, 100*time.Millisecond)
	f := newFakeKrater(t)
	f.syncSeconds = 1
	f.command = `cd "$KRATER_CHECKPOINT_DIR"; echo a > kept; echo b > changed; sleep 2.5; echo longer > changed; echo new > added; exit 3`
	time.AfterFunc(2200*time.Millisecond, func() { f.mu.Lock(); f.storageFails = 100000; f.mu.Unlock() })

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 3 || fmt.Sprint(f.exitCodes) != "[3]" {
		t.Fatalf("Run = %d, %v; exits %v", code, err, f.exitCodes)
	}
	if got := strings.Join(f.unsaved, ""); got != `[{"area":"checkpoints","bytes":11,"files":2},{"area":"logs"}]` {
		t.Errorf("Krater was told %s; stored: %v", got, keys(f.objects))
	}
}

// A proxy in front of Krater (a WAF challenge, Funnel) can answer with a status Krater uses itself.
func TestOnlyKratersOwnAnswersCountAsContactOrRefusal(t *testing.T) {
	const html = "<html><body>Just a moment...</body></html>"
	cases := []struct {
		name    string
		status  int
		body    string
		touched bool
		denied  bool
		ok      bool
	}{
		{"success", 200, `{"ok": true}`, true, false, true},
		{"refusal", 403, `{"error": "gone"}`, true, true, false},
		{"JSON 4xx without a refusal", 422, `{"error": "size must be an integer"}`, true, false, false},
		{"403 challenge page", 403, html, false, false, false},
		{"429 challenge page", 429, html, false, false, false},
		{"403 with a JSON array", 403, `["no"]`, false, false, false},
		{"403 with JSON but no error", 403, `{"detail": "x"}`, true, false, false},
		{"gateway error", 502, html, false, false, false},
		{"JSON 5xx", 503, `{"error": "down"}`, false, false, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.WriteHeader(c.status)
				io.WriteString(w, c.body)
			}))
			defer server.Close()
			start := time.Now().Add(-time.Hour)
			api := &API{BaseURL: server.URL, Token: "t", HTTP: http.DefaultClient, Contact: NewContact(start)}

			err := api.post(context.Background(), "/synced", nil, nil)

			var denied *ErrDenied
			if got := errors.As(err, &denied); got != c.denied {
				t.Errorf("denied = %v, want %v (err %v)", got, c.denied, err)
			}
			if (err == nil) != c.ok {
				t.Errorf("err = %v", err)
			}
			if touched := api.Contact.Last().After(start); touched != c.touched {
				t.Errorf("touched = %v, want %v", touched, c.touched)
			}
		})
	}
}

func TestAJobGetsItsInputsBeforeItsCommand(t *testing.T) {
	f := newFakeKrater(t)
	f.inputs = true
	f.objects["inputs/data/train.csv"] = []byte("rows")
	f.command = `test "$(cat "$KRATER_INPUT_DIR/data/train.csv")" = rows`
	cfg := f.cfg(t)

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v; want 0, nil", code, err)
	}
	for _, key := range keys(f.objects) {
		if strings.HasPrefix(key, "inputs/") && key != "inputs/data/train.csv" {
			t.Errorf("the runner wrote to the project's inputs: %v", keys(f.objects))
		}
	}
}

func TestAJobWhoseInputsCantBeCopiedFailsWithoutRunning(t *testing.T) {
	f := newFakeKrater(t)
	f.inputs, f.inputsGone = true, true
	cfg := f.cfg(t)
	marker := filepath.Join(t.TempDir(), "ran")
	f.command = "touch " + marker

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err == nil || code != SetupFailed {
		t.Fatalf("Run = %d, %v; want %d and an error", code, err, SetupFailed)
	}
	if fmt.Sprint(f.exitCodes) != fmt.Sprint([]int{SetupFailed}) {
		t.Errorf("exit codes reported: %v", f.exitCodes)
	}
	if len(f.setupErrors) != 1 || !strings.Contains(f.setupErrors[0], "The job's inputs data/ are no longer stored.") {
		t.Errorf("Krater was told %q", f.setupErrors)
	}
	if _, statErr := os.Stat(marker); statErr == nil {

		t.Errorf("the command ran without its inputs")
	}
}

// runTimedBox runs a box that saves /workspace every second for `seconds`, holding a notes file.
func runTimedBox(t *testing.T, f *fakeKrater, seconds time.Duration) Config {
	f.kind = "box"
	f.syncSeconds = 1
	cfg := f.cfg(t)
	cfg.Home, cfg.WorkspaceDir, cfg.ProcNet = t.TempDir(), t.TempDir(), t.TempDir()
	os.WriteFile(filepath.Join(cfg.WorkspaceDir, "notes.txt"), []byte("notes"), 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), seconds)
	defer cancel()
	if _, err := Run(ctx, cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil {
		t.Fatal(err)
	}
	return cfg
}

func TestABoxTellsKraterWhenATimedSaveStoredEverything(t *testing.T) {
	f := newFakeKrater(t)

	runTimedBox(t, f, 2500*time.Millisecond)

	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.saves) == 0 || len(f.saveFails) != 0 {
		t.Fatalf("saves %v, failures %v: a timed save must be reported", f.saves, f.saveFails)
	}
	saved := f.saves[0]
	if saved["files"] != 1.0 || saved["bytes"] != 5.0 {
		t.Errorf("report %v: want the stored workspace's 1 file of 5 bytes", saved)
	}
	if seconds, ok := saved["scan_seconds"].(float64); !ok || seconds < 0 || seconds > 5 {
		t.Errorf("scan_seconds %v", saved["scan_seconds"])
	}
	if f.synced != 0 {
		t.Errorf("a timed save confirmed a stop-save (%d): only a save Krater asked for may", f.synced)
	}
}

func TestABoxTellsKraterWhyASaveFailed(t *testing.T) {
	quickRetries(t, 50*time.Millisecond)
	f := newFakeKrater(t)
	f.refuse = "notes.txt"

	runTimedBox(t, f, 2500*time.Millisecond)

	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.saveFails) == 0 {
		t.Fatalf("no failure report; saves %v", f.saves)
	}
	why, _ := f.saveFails[0]["error"].(string)
	if !strings.Contains(why, "notes.txt") || !strings.Contains(why, "quota") {
		t.Errorf("error %q should name the file and the reason", why)
	}
}

func TestABoxStopsReportingSavesToAKraterThatDoesntKnowHow(t *testing.T) {
	f := newFakeKrater(t)
	f.noSaveReports = true

	runTimedBox(t, f, 3500*time.Millisecond)

	f.mu.Lock()
	defer f.mu.Unlock()
	if f.saveReports != 1 {
		t.Errorf("%d save reports: after the first 404 the runner should stop sending them", f.saveReports)
	}
	if string(f.objects["workspace/notes.txt"]) != "notes" {
		t.Errorf("the workspace wasn't saved: %v", keys(f.objects))
	}
}

func TestABoxSavesTheRunnersLogForItsTeam(t *testing.T) {
	f := newFakeKrater(t)
	f.logSyncSeconds = 1
	var logged strings.Builder
	log.SetOutput(&logged)
	defer log.SetOutput(os.Stderr)

	runTimedBox(t, f, 2500*time.Millisecond)

	f.mu.Lock()
	defer f.mu.Unlock()
	saved := string(f.objects["logs/attempt-1.log"])
	if !strings.Contains(saved, "box j1, attempt 1") || !strings.Contains(saved, "workspace files") {
		t.Errorf("the box's saved log lacks the runner's lines:\n%s", saved)
	}
}
