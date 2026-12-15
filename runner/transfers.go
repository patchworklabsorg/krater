package main

import (
	"sort"
	"sync"
	"sync/atomic"
)

// transferCounts counts the bytes the runner itself moves to and from Krater's storage, by area (inputs,
// checkpoints, outputs, workspace, logs) and direction, since the runner started. Metrics reports them beside the
// container's network totals, so a team can tell its own traffic from the runner's restores and saves.
//
// They count the bodies as the HTTP client reads or writes them, a retried part included (it crossed the network
// again too), but not headers or TLS: the network counter sees a little more than the sum.
type transferCounts struct {
	mu    sync.Mutex
	areas map[string]*areaCounts
}

type areaCounts struct{ in, out atomic.Uint64 }

// transfers is the runner's one count: every Syncer adds to it.
var transfers = &transferCounts{}

// counter returns the running count for `area` in one direction, made on first use.
func (t *transferCounts) counter(area string, upload bool) *atomic.Uint64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.areas == nil {
		t.areas = map[string]*areaCounts{}
	}
	a := t.areas[area]
	if a == nil {
		a = &areaCounts{}
		t.areas[area] = a
	}
	if upload {
		return &a.out
	}
	return &a.in
}

// areaTotal is one area's bytes so far.
type areaTotal struct {
	Area    string
	In, Out uint64
}

// Totals returns every area's bytes so far, by area name.
func (t *transferCounts) Totals() []areaTotal {
	t.mu.Lock()
	defer t.mu.Unlock()
	out := make([]areaTotal, 0, len(t.areas))
	for area, a := range t.areas {
		out = append(out, areaTotal{area, a.in.Load(), a.out.Load()})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Area < out[j].Area })
	return out
}
