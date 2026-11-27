package main

import (
	"context"
	"net/http"
	"testing"
)

// A CPU-only machine (docs/compute/multi-cloud.md 4.9) has no nvidia-smi: the runner reports no GPU use at all, rather
// than 0%, so Krater has nothing to call idle.

func TestWithoutNvidiaSMIThereIsNoGPUSample(t *testing.T) {
	t.Setenv("PATH", t.TempDir()) // nowhere to find nvidia-smi

	if util, ok := nvidiaSMI(); ok {
		t.Fatalf("nvidiaSMI() = %v, true on a machine without it", util)
	}
}

func TestACPUMachinesHeartbeatsCarryNoGPUUse(t *testing.T) {
	f := newFakeKrater(t)
	f.stopAfter = 2
	f.command = "sleep 60"
	cfg := f.cfg(t)
	noGPU := func() (float64, bool) { return 0, false } // what nvidiaSMI answers without nvidia-smi

	if _, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU); err != nil {
		t.Fatal(err)
	}

	if len(f.heartbeats) == 0 {
		t.Fatal("no heartbeats")
	}
	for i, beat := range f.heartbeats {
		if _, ok := beat["gpu_util"]; ok {
			t.Errorf("heartbeat %d carries gpu_util: %v", i, beat)
		}
	}
}
