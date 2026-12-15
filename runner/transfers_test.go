package main

import (
	"context"
	"net/http"
	"path/filepath"
	"testing"
	"time"
)

func TestTheRunnersOwnTransfersAreCountedByAreaInEachMinute(t *testing.T) {
	m := &Metrics{}
	t0 := time.Now()
	at := func(sec int, totals ...areaTotal) sample {
		return sample{at: t0.Add(time.Duration(sec) * time.Second), sync: totals}
	}
	m.add(at(0, areaTotal{"inputs", 0, 0}))
	// Checkpoints first move between the first two samples: their 3000 bytes count from then, not from nothing.
	m.add(at(30, areaTotal{"checkpoints", 0, 3000}, areaTotal{"inputs", 600, 0}))
	m.add(at(60, areaTotal{"checkpoints", 0, 3600}, areaTotal{"inputs", 600, 0}))
	m.closeRecord()
	m.add(at(120, areaTotal{"checkpoints", 0, 3600}, areaTotal{"inputs", 600, 0}))
	m.closeRecord()

	got := m.pending(10)
	if len(got) != 2 {
		t.Fatalf("records = %d", len(got))
	}
	cp, in := got[0].Sync["checkpoints"], got[0].Sync["inputs"]
	if cp.OutBytes != 3600 || cp.InBytes != 0 || *cp.OutBps != 60 || *cp.OutPeakBps != 100 || *cp.InBps != 0 {
		t.Fatalf("checkpoints %+v", cp)
	}
	if in.InBytes != 600 || *in.InBps != 10 || *in.InPeakBps != 20 {
		t.Fatalf("inputs %+v", in)
	}
	if got[1].Sync != nil {
		t.Fatalf("a minute that moved nothing reports %+v", got[1].Sync)
	}
}

func TestAStorageTransferCountsInItsArea(t *testing.T) {
	f := newFakeKrater(t)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	dir := t.TempDir()
	write(t, filepath.Join(dir, "model.pt"), "ten bytes!", 0o644)
	sent, received := transfers.counter("checkpoints", true), transfers.counter("checkpoints", false)
	sentBefore, receivedBefore := sent.Load(), received.Load()

	if _, err := NewSyncer(api, "checkpoints", dir, http.DefaultClient).Push(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, err := NewSyncer(api, "checkpoints", t.TempDir(), http.DefaultClient).Restore(context.Background()); err != nil {
		t.Fatal(err)
	}

	if up, down := sent.Load()-sentBefore, received.Load()-receivedBefore; up != 10 || down != 10 {
		t.Fatalf("sent %d, received %d bytes, want 10 each", up, down)
	}
	for _, total := range transfers.Totals() {
		if total.Area == "checkpoints" && total.Out < 10 {
			t.Fatalf("totals %+v", transfers.Totals())
		}
	}
}
