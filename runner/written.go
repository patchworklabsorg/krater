package main

import (
	"context"
	"path/filepath"
	"time"
)

// writtenCount is what the running jobs have written, by one count: spare takes a job's disk off the free disk, which has
// lost already what the job wrote. A job may delete files after the count and write them again, so each byte that got
// free since the count is taken off it. `had` is the measure for that: all that is free, or that this agent knows the use
// of (stored). What a job deletes makes it bigger, and an image or a model that comes or is used leaves it as it is, so
// that it can't hide what was deleted. What else makes it smaller is still taken off in full by spare, while the job or
// the download is here: the shared folders, the copies, and all of a job that isn't in the count. So the count ends when
// one of them does (forgetWritten).
type writtenCount struct {
	had  int64
	used map[string]int64 // by job; nil: there is no count
	turn int              // goes up when a count ends: one that began before is worth nothing
}

const (
	writtenEvery = time.Minute
	// A job can write files and delete them while they are counted. In this time that is less than the machine's reserve.
	writtenMost = 5 * time.Second
)

// forgetWritten is called when a job or a download has ended. a.mu is held.
func (a *Agent) forgetWritten() {
	a.written.turn++
	a.written.used = nil
}

// stored is the free disk with all images and models that jobs need or don't need. a.mu is held.
func (a *Agent) stored(free int64) int64 {
	total := free + a.images.stored() + a.idleBytes()
	for _, j := range a.jobs {
		if !j.gone {
			total += j.lent
		}
	}
	return total
}

// writtenBytes is how much of the running jobs' disk is surely off `free` already. a.mu is held.
func (a *Agent) writtenBytes(free int64) (total int64) {
	if a.written.used == nil || a.ahead.coming != "" { // a part of a model is in none of the figures
		return 0
	}
	for id, used := range a.written.used {
		if j := a.jobs[id]; j != nil && !j.gone {
			total += min(used, max(j.disk-j.lent, 0)) // one that is over its disk has no room of others
		}
	}
	return max(total-max(a.stored(free)-a.written.had, 0), 0)
}

// countWritten counts what the running jobs have in their own folders. One whose files can't be counted has nothing.
func (a *Agent) countWritten() {
	had := func() (int64, error) {
		free, err := a.Host.Free(a.State)
		if err != nil {
			return 0, err
		}
		return a.stored(free), nil
	}
	a.mu.Lock()
	turn, running := a.written.turn, []string{}
	for id, j := range a.jobs {
		if j.phase == phaseRunning && !j.gone {
			running = append(running, id)
		}
	}
	before, err := had()
	a.mu.Unlock()
	if err != nil || len(running) == 0 {
		return
	}
	began, used := time.Now(), map[string]int64{}
	for _, id := range running {
		folder := filepath.Join(a.State, "jobs", id)
		if n, err := a.Host.Used(filepath.Join(folder, "data"), filepath.Join(folder, "work")); err == nil {
			used[id] = n
		}
	}
	took := time.Since(began)
	a.mu.Lock()
	defer a.mu.Unlock()
	after, err := had()
	if a.written.turn != turn {
		return
	}
	a.forgetWritten()
	if err == nil && took <= writtenMost {
		a.written.had, a.written.used = min(before, after), used
	}
}

func (a *Agent) keepCounting(ctx context.Context) {
	for wait := writtenEvery; ; {
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
		began := time.Now()
		a.countWritten()
		wait = max(writtenEvery, 20*time.Since(began)) // a job with very many files costs the machine little
	}
}
