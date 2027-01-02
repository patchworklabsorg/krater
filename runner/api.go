package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"time"
)

// API talks to Krater's /runner/v1/ endpoints with this instance's token. It is the only thing on the machine
// that knows the token, and the token only works for this one instance.
type API struct {
	BaseURL string
	Token   string
	HTTP    *http.Client
	// Contact records each answer from Krater, for the dead-man switch (selfstop.go). Optional.
	Contact *Contact
	exited  atomic.Bool  // Krater knows that the job ended
	Cluster *clusterTeam // of a cluster job: each heartbeat carries its state. Set before the first one
	Shell   *shellHost   // of a job that may have a shell. Set before its command runs
	Limit   *limitClock  // of a job that saves its files in time for its limits (limit.go). Set before its command runs
}

// StartInfo is Krater's answer to /start.
type StartInfo struct {
	JobID                 string   `json:"job_id"`
	Attempt               int      `json:"attempt"`
	Resumed               bool     `json:"resumed"`
	Command               string   `json:"command"`
	Kind                  string   `json:"kind"`
	SSHKeys               []string `json:"ssh_keys"`
	HeartbeatSeconds      int      `json:"heartbeat_seconds"`
	CheckpointSyncSeconds int      `json:"checkpoint_sync_seconds"`
	LogSyncSeconds        int      `json:"log_sync_seconds"`
	// How long the command may take to save and end after Krater or the agent asks it to stop (a SIGTERM), before it
	// is killed. 0 (and from an older Krater): stopWait. A sooner moment that the machine must be clear wins.
	StopGraceSeconds int `json:"stop_grace_seconds"`
	// With no answer from Krater for this long, stop this machine (selfstop.go).
	SelfStopAfterSeconds int `json:"self_stop_after_seconds"`
	// How to stop it, whatever the provider (nil from an older Krater, which sends only the two Vast fields below).
	SelfStop       *SelfStopDescriptor `json:"self_stop"`
	VastInstanceID int64               `json:"vast_instance_id"`
	VastAPIURL     string              `json:"vast_api_url"`
	// The project's secrets, name -> value. Never logged.
	Secrets map[string]string `json:"secrets"`
	// The job asked for project inputs: copy them into $KRATER_INPUT_DIR before the command (restoreInputs).
	Inputs bool `json:"inputs"`
	// A smoke test: set KRATER_SMOKE=1 and stop the command after this many seconds (0: an ordinary job).
	SmokeSeconds int `json:"smoke_seconds"`
	// Krater lets this machine delete the job's stored checkpoints that it replaced (rotate.go); false from an older one.
	FreesCheckpoints bool `json:"frees_checkpoints"`
	// What to do when the job is done (nil from an older Krater: wait, as before).
	Lifecycle *Lifecycle `json:"lifecycle"`
	// One of the machines of a cluster job (cluster.go); nil: the job has one machine.
	Cluster *ClusterInfo `json:"cluster"`
	// The model whose files the job gets first (weights.go); nil: it names none.
	Model *ModelInfo `json:"model"`
	// The job may have a shell (shell.go); nil: it can't.
	Shell *ShellInfo `json:"shell"`
}

// Lifecycle is what the runner does once the job is done.
type Lifecycle struct {
	// "wait": stay up until Krater destroys the machine (Vast restarts a container whose main process ends).
	// "exit": return with the job's exit code; the provider frees the machine (a batch system's slot).
	OnExit string `json:"on_exit"`
}

// ExitsWhenDone says whether Krater told the runner to exit when the job is done rather than wait.
func (i *StartInfo) ExitsWhenDone() bool {
	return i != nil && i.Lifecycle != nil && i.Lifecycle.OnExit == "exit"
}

// Reply is Krater's answer to a heartbeat.
type Reply struct {
	Stop bool `json:"stop"` // the job has ended
	Sync bool `json:"sync"` // save /workspace and confirm: Krater is about to stop the box
	// A box's whole authorized_keys (the owner's keys and any admin's with access now). A pointer, so that a reply
	// without the field (an older Krater, or a batch job) leaves the file alone, while an empty list empties it.
	SSHKeys *[]string `json:"ssh_keys"`
	// The state of a cluster job; nil for any other.
	Cluster *ClusterReply `json:"cluster"`
	// How long the job has until its max runtime or spend cap; nil for a box, a smoke test and from an older Krater.
	Limit *LimitReply `json:"limit"`
	// The shell session that should be open now, of a job that may have one.
	Shell *ShellReply `json:"shell"`
}

// RemoteFile is one stored checkpoint or output.
type RemoteFile struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
	URL  string `json:"url"`
	// Of an input: what is stored under the name now. Blank from an older Krater.
	Version string `json:"version"`
}

// Upload is Krater's answer to /files/{area}/upload: one URL, or a multipart upload with a URL per part.
type Upload struct {
	Name      string   `json:"name"`
	URL       string   `json:"url"`
	UploadID  string   `json:"upload_id"`
	PartBytes int64    `json:"part_bytes"`
	Parts     []string `json:"parts"`
}

// ErrDenied means Krater no longer accepts this token: the machine is being destroyed or the job has ended.
type ErrDenied struct{ Message string }

func (e *ErrDenied) Error() string { return "krater refused the runner: " + e.Message }

// errUnknownEndpoint means Krater answered 404 to the path: it is older than the endpoint (a release rolled back).
var errUnknownEndpoint = errors.New("krater doesn't know this endpoint")

// errRejected means Krater answered that the request itself is wrong (a 400 or 422): the same one would be refused
// again.
var errRejected = errors.New("krater refused the request")

// answerError is an answer that is neither a success nor one of the refusals above, from Krater or a proxy before it.
type answerError struct {
	status int
	text   string
}

func (e *answerError) Error() string { return e.text }

func (a *API) post(ctx context.Context, path string, body any, out any) error {
	var payload io.Reader = http.NoBody
	if body != nil {
		data, err := json.Marshal(body)
		if err != nil {
			return err
		}
		payload = bytes.NewReader(data)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(a.BaseURL, "/")+"/runner/v1"+path, payload)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+a.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := a.HTTP.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	data, _ := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	var answer map[string]any
	isJSON := json.Unmarshal(data, &answer) == nil && answer != nil
	// Only Krater's own answers count as contact: a success, or a refusal in its JSON shape. A proxy in front of it
	// (a WAF challenge, Funnel) answers 403/429/5xx with an HTML page, which must neither end the job nor keep the
	// dead-man switch from firing.
	fromKrater := resp.StatusCode/100 == 2 || (resp.StatusCode/100 == 4 && isJSON)
	if fromKrater {
		a.Contact.Touch(time.Now())
	}
	if resp.StatusCode == http.StatusForbidden && fromKrater {
		if msg, ok := answer["error"].(string); ok {
			return &ErrDenied{Message: msg}
		}
	}
	if resp.StatusCode == http.StatusNotFound && fromKrater {
		return fmt.Errorf("%w: %s", errUnknownEndpoint, path)
	}
	if isJSON && (resp.StatusCode == http.StatusBadRequest || resp.StatusCode == http.StatusUnprocessableEntity) {
		why, _ := answer["error"].(string)
		if why == "" {
			why = truncate(string(data), 300)
		}
		return fmt.Errorf("%w (%d to %s): %s", errRejected, resp.StatusCode, path, why)
	}
	if resp.StatusCode/100 != 2 {
		return &answerError{resp.StatusCode, fmt.Sprintf("krater answered %d to %s: %s", resp.StatusCode, path, truncate(string(data), 300))}
	}
	if out != nil {
		return json.Unmarshal(data, out)
	}
	return nil
}

// Preparing is what came before the start that Krater hears of: a slow one is nobody's guess then.
type Preparing struct {
	SetupSeconds  int    `json:"setup_seconds"`  // from this program's start to its first try
	WaitedSeconds int    `json:"waited_seconds"` // from its first try to this one
	Tries         int    `json:"tries"`          // earlier ones, which got no answer that helped
	Failed        string `json:"failed"`         // how the last of those failed (failedHow)
}

// startTry is how long one /start may take: the answer is small and quick, and the job waits for it.
var startTry = 15 * time.Second

// startWait is the longest pause between tries of /start.
const startWait = 5 * time.Second

// Start reports that the runner started and returns what to run.
func (a *API) Start(ctx context.Context, before Preparing) (*StartInfo, error) {
	ctx, cancel := context.WithTimeout(ctx, startTry)
	defer cancel()
	var info StartInfo
	if err := a.post(ctx, "/start", before, &info); err != nil {
		return nil, err
	}
	return &info, nil
}

// HeartbeatReply reports the machine's state and returns all of Krater's answer.
func (a *API) HeartbeatReply(ctx context.Context, beat map[string]any) (*Reply, error) {
	if links := a.Cluster.beat(); links != nil {
		beat["cluster"] = links
	}
	if a.Limit != nil {
		beat["save_seconds"] = a.Limit.saveSeconds()
	}
	if a.Shell != nil {
		beat["shell"] = a.Shell.beat()
	}
	var out Reply
	if err := a.post(ctx, "/heartbeat", beat, &out); err != nil {
		return nil, err
	}
	a.Cluster.heard(&out)
	a.Limit.heard(&out)
	a.Shell.heard(&out)
	return &out, nil
}

// Synced confirms /workspace was saved.
func (a *API) Synced(ctx context.Context) error {
	return a.post(ctx, "/synced", nil, nil)
}

// WorkspaceSaved reports a save of /workspace that stored everything: `scanSeconds` ago is when it began looking at
// the files (Krater records the save as of then, by its own clock), with how many files and bytes the workspace holds.
func (a *API) WorkspaceSaved(ctx context.Context, scanSeconds float64, files int, bytes int64) error {
	body := map[string]any{"scan_seconds": scanSeconds, "files": files, "bytes": bytes}
	return a.post(ctx, "/workspace/saved", body, nil)
}

// WorkspaceSaveFailed reports a save of /workspace that didn't store everything, and why, for the box's page.
func (a *API) WorkspaceSaveFailed(ctx context.Context, why string) error {
	return a.post(ctx, "/workspace/save-failed", map[string]any{"error": truncate(why, 500)}, nil)
}

// Metrics sends minutes of the machine's resource use (metrics.go). `boot` tells this run of the runner from an
// earlier one on the same machine, so Krater can tell a resent record from a new one by (boot, seq).
func (a *API) Metrics(ctx context.Context, boot string, records []metricRecord) error {
	return a.post(ctx, "/metrics", map[string]any{"boot": boot, "records": records}, nil)
}

// Unsaved is what one area of the job lacks in storage once the runner has given up on its last upload. It goes with the
// exit report, since the log, which says it too, may be what was lost. Never with names: Krater shows it in lists.
type Unsaved struct {
	Area string `json:"area"` // "checkpoints", "outputs" or "logs"
	// How many files and bytes; 0 when that isn't known, and for the log.
	Files int   `json:"files,omitempty"`
	Bytes int64 `json:"bytes,omitempty"`
}

// exitReport is the body of /exit. `unsaved` is always there, as [] when all is stored: without it Krater takes the runner
// for one from before it, which doesn't say.
func exitReport(code int, unsaved []Unsaved) map[string]any {
	if unsaved == nil {
		unsaved = []Unsaved{}
	}
	return map[string]any{"exit_code": code, "unsaved": unsaved}
}

// Exit reports the command's exit code, and which of its files aren't stored.
func (a *API) Exit(ctx context.Context, code int, unsaved []Unsaved) error {
	err := a.post(ctx, "/exit", exitReport(code, unsaved), nil)
	if err == nil {
		a.exited.Store(true)
	}
	return err
}

// ExitSmokeStopped reports the exit of a smoke test's command that the runner stopped when its time was up: `code` is
// its answer to the stop, and Krater counts the test as passed.
func (a *API) ExitSmokeStopped(ctx context.Context, code int, unsaved []Unsaved) error {
	body := exitReport(code, unsaved)
	body["smoke_stopped"] = true
	return a.post(ctx, "/exit", body, nil)
}

// ExitLimitStopped reports the exit of a command that the runner stopped for the job's max runtime or spend cap.
// `saved`, whether its checkpoints and outputs are stored, is for a Krater from before `unsaved`.
func (a *API) ExitLimitStopped(ctx context.Context, code int, saved bool, unsaved []Unsaved) error {
	body := exitReport(code, unsaved)
	body["limit_stopped"], body["saved"] = true, saved
	return a.post(ctx, "/exit", body, nil)
}

// SharedFull tells Krater that this attempt ended because the project's shared folder was over its limit. It answers why
// the job must end now, or blank: then it goes on elsewhere, as it does when Krater can't be asked or doesn't know this.
func (a *API) SharedFull(ctx context.Context) string {
	var answer struct {
		End string `json:"end"`
	}
	var err error
	for range 2 { // the machine may be needed: no longer wait than this
		try, cancel := context.WithTimeout(ctx, sharedFullTry)
		err = a.post(try, "/shared-full", nil, &answer)
		cancel()
		if err == nil {
			return answer.End
		}
		if errors.Is(err, errUnknownEndpoint) {
			break
		}
	}
	logf("can't ask Krater about the full shared folder, so the job goes on elsewhere: %v", err)
	return ""
}

var sharedFullTry = 10 * time.Second

// ExitSetupFailed reports that the job couldn't start on this machine, with why, for its team to read.
func (a *API) ExitSetupFailed(ctx context.Context, why string) error {
	return a.post(ctx, "/exit", map[string]any{"exit_code": SetupFailed, "setup_error": truncate(why, 500)}, nil)
}

// List returns the stored files of an area ("checkpoints" or "outputs").
func (a *API) List(ctx context.Context, area string) ([]RemoteFile, error) {
	var out struct {
		Files []RemoteFile `json:"files"`
	}
	if err := a.post(ctx, "/files/"+area+"/list", nil, &out); err != nil {
		return nil, err
	}
	return out.Files, nil
}

// BeginUpload asks where to upload a file of `size` bytes.
func (a *API) BeginUpload(ctx context.Context, area, name string, size int64) (*Upload, error) {
	var out Upload
	if err := a.post(ctx, "/files/"+area+"/upload", map[string]any{"name": name, "size": size}, &out); err != nil {
		return nil, err
	}
	return &out, nil
}

// UploadAsk is one file of a batch: its stored name and size.
type UploadAsk struct {
	Name string `json:"name"`
	Size int64  `json:"size"`
}

// BatchUpload is Krater's answer for one file of a batch: where to upload it, or why it can't be.
type BatchUpload struct {
	Upload
	Error string `json:"error"`
	Full  bool   `json:"full"` // the project's storage is full
}

// BeginUploads asks where to upload up to 500 files, with one quota check for all of them.
func (a *API) BeginUploads(ctx context.Context, area string, files []UploadAsk) ([]BatchUpload, error) {
	var out struct {
		Uploads []BatchUpload `json:"uploads"`
	}
	if err := a.post(ctx, "/files/"+area+"/upload-batch", map[string]any{"files": files}, &out); err != nil {
		return nil, err
	}
	return out.Uploads, nil
}

// CompleteUpload finishes a multipart upload.
func (a *API) CompleteUpload(ctx context.Context, area, name, uploadID string, etags []string) error {
	body := map[string]any{"name": name, "upload_id": uploadID, "etags": etags}
	return a.post(ctx, "/files/"+area+"/complete", body, nil)
}

// Delete removes stored files of an area. Krater allows it for a box's workspace and a job's own checkpoints only.
func (a *API) Delete(ctx context.Context, area string, names []string) error {
	return a.post(ctx, "/files/"+area+"/delete", map[string]any{"names": names}, nil)
}

// retryFirstWait is the pause after the first failure; it doubles up to 32 s. A variable so tests needn't wait.
var retryFirstWait = 2 * time.Second

// retry calls fn until it succeeds, Krater refuses the token, or the deadline passes.
func retry(ctx context.Context, deadline time.Duration, fn func() error) error {
	return retryWithin(ctx, deadline, 32*time.Second, fn)
}

// retryWithin is retry with pauses of at most `most`.
func retryWithin(ctx context.Context, deadline, most time.Duration, fn func() error) error {
	end := time.Now().Add(deadline)
	return retryUntil(ctx, func(error) time.Time { return end }, most, fn)
}

// retryUntil is retryWithin with an end for each error.
func retryUntil(ctx context.Context, end func(err error) time.Time, most time.Duration, fn func() error) error {
	wait := retryFirstWait
	for {
		err := fn()
		if err == nil {
			return nil
		}
		var denied *ErrDenied
		if errors.As(err, &denied) || errors.Is(err, errPartWalked) || time.Now().After(end(err)) {
			return err
		}
		logf("%v; retrying in %s", err, wait)
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(wait):
		}
		wait = min(wait*2, most)
	}
}

func truncate(s string, n int) string {
	if len(s) <= n {
		return s
	}
	return s[:n]
}
