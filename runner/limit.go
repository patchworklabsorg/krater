package main

import (
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

// LimitReply is what a heartbeat's answer says about the job's max runtime and spend cap: the job is at the first of
// them in `In` seconds, `Why` names it, and the command may be stopped at most `Most` seconds ahead of it.
type LimitReply struct {
	In   int    `json:"in"`
	Why  string `json:"why"`
	Most int    `json:"most"`
}

// limitClock stops the command just early enough that its files are stored when the job is at its limit: outputs go up
// only once the command has ended, so a machine that Krater destroys at the limit loses them. How long that takes is an
// estimate, from what isn't stored yet and how fast this machine uploaded so far. Krater waits a while for a save that
// takes longer (krater/compute/limits.py). A cluster's machines stop together, when Krater says so: there the clock only
// tells Krater its estimate.
type limitClock struct {
	syncers []*Syncer
	speed   *uploadSpeed

	mu   sync.Mutex
	at   time.Time // zero while Krater names no limit
	why  string
	most time.Duration

	estimating sync.Mutex // so that only a push, and not another estimate, holds a Syncer
}

// Variables so that tests can shorten them.
var (
	// limitStopTime is for the command to end once it is asked to, and for the reports after the last file.
	limitStopTime = 15 * time.Second
	limitEvery    = 5 * time.Second
	// limitNear is how long before the earliest stop the clock begins to look at the files.
	limitNear = 3 * time.Minute
)

const (
	// limitStopWhy begins the runner's log line when it stops the command for a limit (and `stop` knows it by that).
	limitStopWhy = "stopping the command in time to save its files before the job's limit"
	// usualUpload, in bytes per second, is taken until the machine has uploaded something.
	usualUpload = 25e6
	// filesPerSecond: many small files take longer than their size says.
	filesPerSecond = 40
)

func (l *limitClock) heard(reply *Reply) {
	if l == nil {
		return
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if reply.Limit == nil {
		l.at = time.Time{}
		return
	}
	l.at = time.Now().Add(time.Duration(reply.Limit.In) * time.Second)
	l.why, l.most = reply.Limit.Why, time.Duration(reply.Limit.Most)*time.Second
}

// left is the time to the limit, and the most that the command may be stopped ahead of it.
func (l *limitClock) left() (left, most time.Duration, why string, ok bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return time.Until(l.at), l.most, l.why, !l.at.IsZero()
}

// needs estimates how long the save takes from the moment the command is asked to end.
func (l *limitClock) needs() time.Duration {
	l.estimating.Lock()
	defer l.estimating.Unlock()
	files, size := 0, int64(0)
	for _, s := range l.syncers {
		n, b := s.Unsaved()
		files, size = files+n, size+b
	}
	upload := 1.2*float64(size)/l.speed.perSecond() + float64(files)/filesPerSecond
	return limitStopTime + time.Duration(upload*float64(time.Second))
}

// saveSeconds is the estimate for a heartbeat: 0 while the limit is far away.
func (l *limitClock) saveSeconds() int {
	left, most, _, ok := l.left()
	if !ok || left > most+limitNear {
		return 0
	}
	return int(l.needs() / time.Second)
}

// watch stops the command in time. It first has `ask` send a heartbeat, since a member may have raised the limit after
// the last one.
func (l *limitClock) watch(done <-chan struct{}, ask func(), stop func(why string)) {
	asked := false
	for {
		pause := limitEvery
		if left, most, why, ok := l.left(); ok && left <= most+limitNear {
			began := time.Now()
			needs := min(l.needs(), most)
			pause = max(pause, 10*time.Since(began)) // a walk over very many files mustn't fill the disk's time
			switch {
			case left > needs:
				asked = false
				pause = min(pause, max(left-needs, 50*time.Millisecond))
			case !asked:
				asked = true
				ask()
				continue
			default:
				stop(fmt.Sprintf("%s: %s, in %s", limitStopWhy, why, max(left, 0).Round(time.Second)))
				return
			}
		}
		select {
		case <-done:
			return
		case <-time.After(pause):
		}
	}
}

// Unsaved is how many files, and how many bytes of them, a Push would upload now. While one runs it is what that one set
// out to upload.
func (s *Syncer) Unsaved() (files int, size int64) {
	if !s.mu.TryLock() {
		return int(s.goingFiles.Load()), s.goingBytes.Load()
	}
	defer s.mu.Unlock()
	_ = s.files().WalkDir(s.Dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			if os.IsNotExist(err) {
				return nil
			}
			return err
		}
		if d.IsDir() || !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		rel, err := filepath.Rel(s.Dir, path)
		if err != nil {
			return nil
		}
		name := filepath.ToSlash(rel)
		if isPartial(name) || s.uploaded[name] == stampOf(info) {
			return nil
		}
		files, size = files+1, size+info.Size()
		return nil
	})
	return files, size
}

// missing is what the last push, which failed, left out of storage. Without counts where they would be a guess: a cluster's
// machine holds back some files of its steps on purpose.
func (s *Syncer) missing() Unsaved {
	if s.Steps {
		return Unsaved{Area: s.Area}
	}
	files, size := s.Unsaved()
	return Unsaved{Area: s.Area, Files: files, Bytes: size}
}

// uploadSpeed is how fast this machine's uploads went, the later ones counting more.
type uploadSpeed struct {
	mu    sync.Mutex
	bytes float64 // per second; 0 until something was measured
}

// speedLeast: a smaller upload is mostly waiting for answers, and says nothing about a large one.
const speedLeast = 4 << 20

func (u *uploadSpeed) note(size int64, took time.Duration) {
	if u == nil || size < speedLeast || took <= 0 {
		return
	}
	u.mu.Lock()
	defer u.mu.Unlock()
	now := float64(size) / took.Seconds()
	if u.bytes > 0 {
		now = (u.bytes + now) / 2
	}
	u.bytes = now
}

func (u *uploadSpeed) perSecond() float64 {
	if u == nil {
		return usualUpload
	}
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.bytes <= 0 {
		return usualUpload
	}
	return u.bytes
}

func stoppedForLimit(why string) bool { return strings.HasPrefix(why, limitStopWhy) }
