package main

import (
	"context"
	"errors"
	"slices"
	"time"
)

// aheadImages are the images that Krater wants here before a job needs them: a running cluster's, on the machines that
// would replace one that it loses. Under Agent.mu.
type aheadImages struct {
	wanted map[string][]SIF // by machine, from Krater's latest answer to it
	coming string           // the one that is on its way
	stop   context.CancelFunc
	failed map[string]time.Time // no new try before
}

// aheadAgain is the wait after an image that didn't come or had no room.
var aheadAgain = 10 * time.Minute

// fetchAhead takes what Krater's answer to the machine wants. Without a machine, all is off.
func (a *Agent) fetchAhead(m *machine, wanted []SIF) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if m == nil {
		a.ahead.wanted = nil
	} else {
		if a.ahead.wanted == nil {
			a.ahead.wanted = map[string][]SIF{}
		}
		a.ahead.wanted[m.ID] = wanted[:min(len(wanted), maxImages)]
	}
	a.lookAhead()
}

// lookAhead starts a download, or stops the one that runs: there is one at a time, and none while the partner uses the
// machine or a job gets ready, which it could take the network and the room from. What came so far stays for the next
// try, also for a job's own. a.mu is held.
func (a *Agent) lookAhead() {
	getsReady := false
	for _, j := range a.jobs {
		getsReady = getsReady || (!j.gone && j.phase == phaseStarting)
	}
	var wanted []SIF
	if a.busy == "" && !getsReady {
		for _, m := range a.machines {
			wanted = append(wanted, a.ahead.wanted[m.ID]...)
		}
	}
	if a.ahead.coming != "" {
		if !slices.ContainsFunc(wanted, func(s SIF) bool { return s.SHA256 == a.ahead.coming }) {
			a.ahead.stop()
		}
		return
	}
	here := a.images.Names(1 << 20)
	for _, sif := range wanted {
		if !sha256Hex.MatchString(sif.SHA256) || sif.Bytes <= 0 || sif.Bytes > biggestImage || slices.Contains(here, sif.SHA256) ||
			time.Now().Before(a.ahead.failed[sif.SHA256]) {
			continue
		}
		ctx, stop := context.WithCancel(context.Background())
		a.ahead.coming, a.ahead.stop = sif.SHA256, stop
		go a.getAhead(ctx, sif)
		return
	}
}

func (a *Agent) getAhead(ctx context.Context, sif SIF) {
	began := time.Now()
	err := a.images.Ahead(ctx, sif)
	a.mu.Lock()
	defer a.mu.Unlock()
	switch {
	case err == nil:
		logf("an image that a job may need soon is here (%d MB in %s)", sif.Bytes>>20, time.Since(began).Round(time.Second))
	case ctx.Err() != nil: // it goes on from there
	default:
		if errors.Is(err, errNoRoom) {
			logf("no room for an image that a job may need soon")
		} else {
			logf("an image that a job may need soon didn't come: %v", withoutURL(err))
		}
		if a.ahead.failed == nil || len(a.ahead.failed) > 1000 {
			a.ahead.failed = map[string]time.Time{}
		}
		a.ahead.failed[sif.SHA256] = time.Now().Add(aheadAgain)
	}
	a.ahead.stop()
	a.ahead.coming = ""
	a.lookAhead()
}
