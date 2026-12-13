package main

import (
	"bufio"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// SSHPort is the port whose established connections count as open sessions.
const SSHPort = 22

// writeAuthorizedKeys replaces ~/.ssh/authorized_keys with exactly the keys Krater sent: the box owner's, and any
// admin's with access now. Krater stores keys as `type base64` only, so a line can't carry options; the runner still
// drops anything that isn't one line. The file is replaced in one rename, so sshd never reads half of it.
func writeAuthorizedKeys(home string, keys []string) error {
	dir := filepath.Join(home, ".ssh")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if err := os.Chmod(dir, 0o700); err != nil {
		return err
	}
	var lines []string
	for _, key := range keys {
		key = strings.TrimSpace(key)
		if key == "" || strings.ContainsAny(key, "\r\n") || len(strings.Fields(key)) != 2 {
			continue
		}
		lines = append(lines, key)
	}
	path := filepath.Join(dir, "authorized_keys")
	tmp := path + ".krater-partial"
	if err := os.WriteFile(tmp, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

// countSessions counts established TCP connections to local `port`, from /proc/net/tcp and tcp6.
func countSessions(procNet string, port int) int {
	n := 0
	for _, name := range []string{"tcp", "tcp6"} {
		file, err := os.Open(filepath.Join(procNet, name))
		if err != nil {
			continue
		}
		scanner := bufio.NewScanner(file)
		scanner.Scan() // header
		for scanner.Scan() {
			fields := strings.Fields(scanner.Text())
			if len(fields) < 4 || fields[3] != "01" { // 01 = ESTABLISHED
				continue
			}
			local := fields[1]
			colon := strings.LastIndexByte(local, ':')
			if colon < 0 {
				continue
			}
			if hexPort(local[colon+1:]) == port {
				n++
			}
		}
		file.Close()
	}
	return n
}

func hexPort(s string) int {
	v := 0
	for _, c := range s {
		switch {
		case c >= '0' && c <= '9':
			v = v*16 + int(c-'0')
		case c >= 'A' && c <= 'F':
			v = v*16 + int(c-'A'+10)
		case c >= 'a' && c <= 'f':
			v = v*16 + int(c-'a'+10)
		default:
			return -1
		}
	}
	return v
}

// boxSaveWindow bounds one round of retries at saving /workspace. It must stay well under Krater's box sync
// deadline (minutes), and heartbeats pause while it runs.
var boxSaveWindow = 60 * time.Second

// saveWorkspace pushes /workspace, retrying a transient storage error for a bounded time.
func saveWorkspace(ctx context.Context, workspace *Syncer) error {
	return retry(ctx, boxSaveWindow, func() error {
		_, err := workspace.Push(ctx)
		return err
	})
}

// saveReporter tells Krater how each save of /workspace went, so the box's page can say when it was last saved and
// why a save failed. Krater older than these endpoints answers 404: then it stops asking.
type saveReporter struct {
	api       *API
	workspace *Syncer
	off       bool
}

// report sends a save's outcome: `began` is when the save started looking at the files.
func (r *saveReporter) report(ctx context.Context, began time.Time, saveErr error) {
	if r.off {
		return
	}
	var err error
	if saveErr == nil {
		files, size := r.workspace.StoredTotals()
		err = r.api.WorkspaceSaved(ctx, time.Since(began).Seconds(), files, size)
	} else {
		err = r.api.WorkspaceSaveFailed(ctx, saveErr.Error())
	}
	switch {
	case errors.Is(err, errUnknownEndpoint):
		r.off = true
	case err != nil && ctx.Err() == nil:
		logf("could not tell Krater how the save went: %v", err)
	}
}

// sameKeys reports whether two key lists are the same, in order.
func sameKeys(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

// boxSave is one save of /workspace, run beside the heartbeats: `forStop` when Krater asked for it before stopping
// the box, and then it is confirmed once it succeeds.
type boxSave struct {
	forStop bool
	began   time.Time
	pushed  int
	err     error
}

// runBox keeps a box going: it reports sessions and GPU use, applies the key list each heartbeat reply carries (so
// an admin's access starts and ends within a heartbeat), saves /workspace on a timer and whenever Krater is about to
// stop the machine, and never returns on its own (Krater stops or destroys the machine).
//
// Saves run in their own goroutine, one at a time, and the heartbeats go on meanwhile. Production, 2026-12-12: a box
// whose /workspace held a multi-GB virtual environment took over 30 minutes to save at 1-5 MB/s, sent no heartbeat
// all that time, and Krater stopped it as lost (the heartbeat timeout), twice in two hours.
func runBox(ctx context.Context, api *API, info *StartInfo, workspace *Syncer, gpu func() (float64, bool), procNet, home string) {
	reporter := &saveReporter{api: api, workspace: workspace}
	sampler := newGPUSampler(gpu)
	sampler.take()
	go sampler.run(ctx, 15*time.Second)
	beatEvery := seconds(info.HeartbeatSeconds, 60)
	syncEvery := seconds(info.CheckpointSyncSeconds, 600)
	lastSync := time.Now()
	// The keys last written. Unknown until the first reply carries a list, so that one is always written: it also
	// repairs a write that failed at start.
	var installed []string
	keysKnown := false
	// The save running now (nil: none), and whether Krater asked for a stop-save while a timed one was running.
	var running *boxSave
	stopSaveWanted := false
	done := make(chan *boxSave, 1)
	startSave := func(forStop bool) {
		save := &boxSave{forStop: forStop, began: time.Now()}
		running = save
		go func() {
			if forStop {
				save.err = saveWorkspace(ctx, workspace)
			} else {
				save.pushed, save.err = workspace.Push(ctx)
			}
			done <- save
		}()
	}
	finishSave := func(save *boxSave) {
		running = nil
		lastSync = time.Now()
		if ctx.Err() != nil {
			return
		}
		reporter.report(ctx, save.began, save.err)
		switch {
		case !save.forStop && save.err != nil:
			logf("saving /workspace failed: %v", save.err)
		case !save.forStop:
			if save.pushed > 0 {
				logf("saved %d workspace files", save.pushed)
			}
		case save.err != nil:
			// Confirm only a save that happened: Krater takes the confirmation for "/workspace is safe" and stops
			// the box. On failure say nothing: Krater keeps asking on every heartbeat until its sync deadline, when
			// it records the box as not saved.
			logf("saving /workspace failed, NOT confirming the save to Krater: %v", save.err)
		default:
			if err := api.Synced(ctx); err != nil {
				logf("could not confirm the save: %v", err)
			} else {
				logf("saved /workspace; Krater stops the box next")
			}
		}
		if stopSaveWanted {
			// Krater asked while a timed save ran: that save may have missed files changed since it began.
			stopSaveWanted = false
			startSave(true)
		}
	}
	ticker := time.NewTicker(beatEvery)
	defer ticker.Stop()
	beatDue := true
	for {
		if beatDue {
			beatDue = false
			// key_updates: this runner applies `ssh_keys` from a reply, which Krater needs before it grants an admin
			// access.
			beat := map[string]any{"phase": "box", "sessions": countSessions(procNet, SSHPort), "key_updates": true}
			if util, ok := sampler.average(); ok {
				beat["gpu_util"] = util
			}
			addNetUse(beat)
			reply, err := api.HeartbeatReply(ctx, beat)
			var denied *ErrDenied
			if errors.As(err, &denied) {
				logf("Krater no longer accepts this box: %v", err)
				return
			}
			if err != nil {
				logf("heartbeat failed: %v", err)
			} else {
				if reply.SSHKeys != nil && (!keysKnown || !sameKeys(*reply.SSHKeys, installed)) {
					if err := writeAuthorizedKeys(home, *reply.SSHKeys); err != nil {
						logf("could not update authorized_keys: %v", err)
					} else {
						if keysKnown {
							logf("authorized_keys now has %d SSH keys", len(*reply.SSHKeys))
						}
						installed = append([]string(nil), (*reply.SSHKeys)...)
						keysKnown = true
					}
				}
				switch {
				case reply.Sync && running == nil:
					startSave(true)
				case reply.Sync && !running.forStop:
					stopSaveWanted = true
				case !reply.Sync && running == nil && time.Since(lastSync) >= syncEvery:
					startSave(false)
				}
			}
		}
		select {
		case <-ctx.Done():
			if running != nil {
				<-done // the save sees the same ctx and gives up; don't leave it writing after Run returns
			}
			return
		case save := <-done:
			finishSave(save)
		case <-ticker.C:
			beatDue = true
		}
	}
}
