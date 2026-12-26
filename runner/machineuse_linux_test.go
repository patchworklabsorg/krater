package main

import (
	"context"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func sampleFiles(t *testing.T, root string, files map[string]string) {
	t.Helper()
	for name, text := range files {
		path := filepath.Join(root, name)
		must(t, os.MkdirAll(filepath.Dir(path), 0o700))
		must(t, os.WriteFile(path, []byte(text), 0o600))
	}
}

func TestTheMachinesCountersAreRead(t *testing.T) {
	proc, network := t.TempDir(), t.TempDir()
	sampleFiles(t, proc, map[string]string{
		"stat":    "cpu  100 5 50 800 40 1 2 3 70 9\ncpu0 1 1 1 1\ncpu1 1 1 1 1\nintr 12\n",
		"meminfo": "MemTotal:       1000 kB\nMemFree:         100 kB\nMemAvailable:    400 kB\n",
	})
	card := func(name, device, state, speed, in, out string) {
		files := map[string]string{name + "/operstate": state, name + "/speed": speed,
			name + "/statistics/rx_bytes": in, name + "/statistics/tx_bytes": out}
		if device != "" {
			files[name+"/device/vendor"] = device
		}
		sampleFiles(t, network, files)
	}
	card("enp1s0", "0x1", "up\n", "1000\n", "10\n", "20\n")
	card("enp2s0", "0x1", "up\n", "-1\n", "1\n", "2\n")
	card("enp3s0", "0x1", "down\n", "100000\n", "3\n", "4\n")
	for _, virtual := range []string{"lo", "br-1", "veth2", "docker0", "wg0"} {
		card(virtual, "", "up\n", "400000\n", "999\n", "999\n")
	}
	c := readCounters(proc, network, proc)
	// The guests' time (70 and 9) is in user and nice already.
	if !c.cpuOK || c.cpuTotal != 1001 || c.cpuIdle != 840 || c.cores != 2 {
		t.Errorf("cpu: %d of %d, %d cores", c.cpuIdle, c.cpuTotal, c.cores)
	}
	if !c.memOK || c.memTotal != 1000*1024 || c.memUsed != 600*1024 {
		t.Errorf("memory: %d of %d", c.memUsed, c.memTotal)
	}
	if !c.diskOK || c.diskTotal <= 0 || c.diskUsed < 0 || c.diskUsed > c.diskTotal {
		t.Errorf("disk: %d of %d", c.diskUsed, c.diskTotal)
	}
	if len(c.cards) != 3 || c.cards["enp1s0"] != (cardBytes{10, 20}) || c.netSpeed != 125_000_000 {
		t.Errorf("cards %v at %d", c.cards, c.netSpeed)
	}
	nothing := readCounters(t.TempDir(), t.TempDir(), filepath.Join(proc, "none"))
	if nothing.cpuOK || nothing.memOK || nothing.diskOK || nothing.cards != nil || nothing.netSpeed != 0 {
		t.Errorf("from nothing: %+v", nothing)
	}
}

func TestTheGPUsAreKnownByUUID(t *testing.T) {
	got := parseNvidiaByUUID("GPU-b, 0, 97, 1024, 2048, 66, 310.5, 350.00, NVIDIA A, B\r\n" +
		"GPU-a, 1, [N/A], [N/A], 2048, [N/A], [N/A], [N/A], NVIDIA A\nUnable to determine the device handle\n")
	if len(got) != 2 || *got["GPU-b"].Util != 97 || *got["GPU-b"].MemUsed != 1<<30 || *got["GPU-b"].PowerCap != 350 {
		t.Errorf("read: %+v", got)
	}
	if a := got["GPU-a"]; a.Util != nil || a.MemTotal == nil {
		t.Errorf("GPU-a: %+v", a)
	}
}

// fakeUse is a sampler over counters that a test sets before each look.
type fakeUse struct {
	*useSampler
	now  hostCounters
	gpu  map[string]gpuReading
	time time.Time
}

func newFakeUse() *fakeUse {
	f := &fakeUse{time: time.Now()}
	f.useSampler = newUseSampler(func() hostCounters { return f.now }, func() map[string]gpuReading { return f.gpu })
	f.pause(false)
	return f
}

// after looks at counters that moved on for 15 s: of 100 ticks `busy` were busy.
func (f *fakeUse) after(busy, in uint64) {
	f.time = f.time.Add(15 * time.Second)
	f.now.cpuOK, f.now.cpuTotal, f.now.cpuIdle = true, f.now.cpuTotal+100, f.now.cpuIdle+100-busy
	card := f.now.cards["enp1s0"]
	f.now.cards = map[string]cardBytes{"enp1s0": {card.in + in, card.out + 2*in}}
	f.look(f.time)
}

func TestAUseFigureHasTheMeanOfAMinuteAndTheCPUsPeak(t *testing.T) {
	f := newFakeUse()
	f.now = hostCounters{cores: 64, memOK: true, memTotal: 100, diskOK: true, diskTotal: 1000, netSpeed: 125_000_000}
	gpu := func(util float64) map[string]gpuReading {
		return map[string]gpuReading{"GPU-1": {Util: f64(util), MemUsed: i64(10), MemTotal: i64(20), TempC: f64(66),
			PowerW: f64(310), PowerCap: f64(350)}}
	}
	one := []GPU{usedGPU("GPU-1")}
	f.after(0, 0)
	if f.report(f.time, one) != nil {
		t.Fatal("a figure from one look, which has no rates")
	}
	// Five intervals: the first of them is more than a minute old at the end.
	for i, busy := range []uint64{100, 10, 30, 80, 40} {
		f.now.memUsed, f.now.diskUsed = int64(10*i), int64(100*i)
		f.gpu = gpu(float64(busy))
		f.after(busy, 1500*busy)
	}
	r := f.report(f.time.Add(12*time.Second), one)
	if r == nil || r.AgeSeconds != 12 || r.Seconds != 60 || *r.CPUPercent != 40 || *r.CPUPeak != 80 || *r.CPUCores != 64 {
		t.Fatalf("cpu: %+v", r)
	}
	if *r.MemBytes != 25 || *r.MemTotal != 100 || *r.DiskUsed != 250 || *r.DiskTotal != 1000 {
		t.Errorf("levels: mem %d, disk %d", *r.MemBytes, *r.DiskUsed)
	}
	if *r.NetInBps != 4000 || *r.NetOutBps != 8000 || *r.NetSpeed != 125_000_000 {
		t.Errorf("network: %v in, %v out", *r.NetInBps, *r.NetOutBps)
	}
	if g := r.GPUs[0]; g.Index != 0 || *g.Util != 40 || *g.MemBytes != 10 || *g.PowerLimitW != 350 {
		t.Errorf("gpu: %+v", g)
	}
	if f.report(f.time.Add(useStale+time.Second), one) != nil {
		t.Error("an old figure")
	}
}

func usedGPU(uuid string) GPU { return GPU{GPUDevice: GPUDevice{UUID: uuid}} }

func TestACardThatAppearsIsNoTrafficAndIowaitMayGoBack(t *testing.T) {
	f := newFakeUse()
	f.now = hostCounters{cpuOK: true, cpuTotal: 100, cpuIdle: 50, cards: map[string]cardBytes{"a": {100, 100}}}
	f.look(f.time)
	f.now = hostCounters{cpuOK: true, cpuTotal: 200, cpuIdle: 40, cards: map[string]cardBytes{"a": {250, 100}, "b": {1 << 40, 1 << 40}}}
	f.look(f.time.Add(15 * time.Second))
	r := f.report(f.time.Add(15*time.Second), nil)
	if *r.NetInBps != 10 || *r.NetOutBps != 0 || *r.CPUPercent != 100 {
		t.Errorf("%v in, %v out, cpu %v", *r.NetInBps, *r.NetOutBps, *r.CPUPercent)
	}
	said, err := json.Marshal(r)
	must(t, err)
	if strings.Contains(string(said), "mem_") || strings.Contains(string(said), "disk_") || strings.Contains(string(said), "gpus") {
		t.Errorf("figures that nobody read: %s", said)
	}
}

func TestAPauseDropsWhatWasGatheredAndWhereRatesStart(t *testing.T) {
	f := newFakeUse()
	f.after(10, 0)
	f.after(10, 100)
	f.pause(true)
	f.after(100, 1<<30) // the partner's own
	if f.report(f.time, nil) != nil {
		t.Fatal("a figure while paused")
	}
	f.pause(false)
	f.after(20, 1500)
	if f.report(f.time, nil) != nil {
		t.Fatal("rates from before the pause")
	}
	f.after(20, 1500)
	if r := f.report(f.time, nil); *r.CPUPercent != 20 || *r.NetInBps != 100 || r.Seconds != 15 {
		t.Errorf("after the pause: cpu %v, %v in, %v s", *r.CPUPercent, *r.NetInBps, r.Seconds)
	}
	// A look that the pause came into says nothing either.
	f.counters = func() hostCounters { f.pause(true); f.pause(false); return f.now }
	f.after(20, 1500)
	if f.report(f.time, nil) != nil || f.last != nil {
		t.Error("a look from before the pause was kept")
	}
}

// looked has the agent look twice, 15 s apart, as its own goroutine would.
func looked(a *Agent) {
	a.use.look(time.Now().Add(-15 * time.Second))
	a.use.look(time.Now())
}

func TestAPollSaysTheUseOfItsOwnGPUsAndNoName(t *testing.T) {
	k := newPollKrater(t)
	var ticks atomic.Uint64
	h := &fakeHost{gpus: []GPU{gpu(1, "A"), gpu(2, "A"), gpu(3, "B")}}
	h.counters = func() hostCounters {
		n := ticks.Add(1)
		return hostCounters{cpuOK: true, cpuTotal: 100 * n, cpuIdle: 60 * n, cores: 8, memOK: true, memUsed: 1, memTotal: 2,
			diskOK: true, diskUsed: 3, diskTotal: 4, cards: map[string]cardBytes{"enp1s0": {1000 * n, 500 * n}}, netSpeed: 125_000_000}
	}
	h.gpuUse = func() map[string]gpuReading {
		out := map[string]gpuReading{}
		for uuid, util := range map[string]float64{"GPU-1": 10, "GPU-2": 20, "GPU-3": 30, "GPU-9": 90} {
			out[uuid] = gpuReading{Vendor: "nvidia", Name: "a name", Util: f64(util), MemUsed: i64(8 << 30),
				MemTotal: i64(24 << 30), TempC: f64(66), PowerW: f64(310), PowerCap: f64(350)}
		}
		return out
	}
	a := newAgent(t, k, h)
	a.pollAll()
	for _, p := range k.seen() {
		if p.Use != nil {
			t.Fatalf("a use before the first figure: %+v", p.Use)
		}
	}
	a.lookAround()
	looked(a)
	before := len(k.seen())
	a.pollAll()
	polls := k.seen()[before:]
	if len(polls) != 2 {
		t.Fatalf("%d polls", len(polls))
	}
	for i, p := range polls {
		m := a.machines[i]
		if p.Use == nil || len(p.Use.GPUs) != len(m.GPUs) || p.Machine != m.ID || p.AgentVersion != agentVersion {
			t.Fatalf("machine %d: %+v", i, p.Use)
		}
		for place, g := range p.Use.GPUs {
			want := float64(10 * m.GPUs[place].Minor) // the fake GPU's number
			if g.Index != place || *g.Util != want {
				t.Errorf("machine %d, place %d: index %d with use %v, not %v", i, place, g.Index, *g.Util, want)
			}
		}
		said, err := json.Marshal(p.Use)
		must(t, err)
		t.Log("use", string(said))
		if regexp.MustCompile(`enp|GPU-|a name|\d+\.\d+\.\d+\.\d+`).Match(said) {
			t.Errorf("a name or an address: %s", said)
		}
	}
	// The partner takes the machine: nothing is said, and nothing is looked at.
	must(t, os.WriteFile(filepath.Join(a.State, "pause"), nil, 0o600))
	a.lookAround()
	read := ticks.Load()
	looked(a)
	a.pollAll()
	if k.last().Use != nil || ticks.Load() != read {
		t.Errorf("while paused: %+v, %d looks", k.last().Use, ticks.Load()-read)
	}
	must(t, os.Remove(filepath.Join(a.State, "pause")))
	a.lookAround()
	a.pollAll()
	if k.last().Use != nil {
		t.Error("what was gathered before the pause is still said")
	}
}

// Outside the site's hours the machine is the partner's, also when the agent sees nobody use it.
func TestNoUseIsSaidOutsideTheSitesHours(t *testing.T) {
	k := newPollKrater(t)
	var ticks atomic.Uint64
	h := &fakeHost{}
	h.counters = func() hostCounters {
		n := ticks.Add(1)
		return hostCounters{cpuOK: true, cpuTotal: 100 * n, cpuIdle: 60 * n}
	}
	a := newAgent(t, k, h)
	a.lookAround()
	looked(a)
	if ticks.Load() != 0 {
		t.Error("it looked before Krater said the hours")
	}
	a.pollAll()
	a.lookAround()
	looked(a)
	a.pollAll()
	if k.last().Use == nil {
		t.Fatal("nothing in the site's hours")
	}
	k.set(func() { k.answer.StopBy = time.Now().Add(-time.Second).Format(time.RFC3339) })
	a.pollAll() // learns that they are over
	a.pollAll()
	if k.last().Use != nil {
		t.Error("a use after the hours")
	}
	a.lookAround()
	read := ticks.Load()
	looked(a)
	if ticks.Load() != read {
		t.Error("it looked after the hours")
	}
}

func TestAHangingGPUToolDelaysNoPollAndRunsOnce(t *testing.T) {
	k := newPollKrater(t)
	hang := make(chan struct{})
	defer close(hang)
	var calls, ticks atomic.Uint64
	h := &fakeHost{}
	h.counters = func() hostCounters {
		n := ticks.Add(1)
		return hostCounters{cpuOK: true, cpuTotal: 100 * n, cpuIdle: 60 * n}
	}
	h.gpuUse = func() map[string]gpuReading { calls.Add(1); <-hang; return nil }
	a := newAgent(t, k, h)
	a.use.patience = time.Second
	a.pollAll()
	a.lookAround()
	looking := make(chan struct{})
	go func() { looked(a); close(looking) }()
	until(t, "the tool is asked", func() bool { return calls.Load() == 1 })
	began := time.Now()
	a.pollAll()
	if waited := time.Since(began); waited > 500*time.Millisecond {
		t.Errorf("the poll waited %v", waited)
	}
	<-looking
	a.pollAll()
	if use := k.last().Use; use == nil || use.CPUPercent == nil || use.GPUs != nil || calls.Load() != 1 {
		t.Errorf("without the GPUs: %+v after %d questions", use, calls.Load())
	}
}

func TestTheAgentLooksByItselfAndNotWhileItIsPaused(t *testing.T) {
	k := newPollKrater(t)
	var ticks atomic.Uint64
	h := &fakeHost{}
	h.counters = func() hostCounters { return hostCounters{cores: int(ticks.Add(1))} }
	a := newAgent(t, k, h)
	a.pollAll() // Krater says the site's hours
	a.use.every = 5 * time.Millisecond
	must(t, os.WriteFile(filepath.Join(a.State, "pause"), nil, 0o600))
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { a.watch(ctx); close(done) }()
	t.Cleanup(func() { cancel(); <-done })
	time.Sleep(100 * time.Millisecond)
	if ticks.Load() != 0 {
		t.Fatal("it looked at a machine that the partner keeps")
	}
	must(t, os.Remove(filepath.Join(a.State, "pause")))
	until(t, "a figure", func() bool {
		r := a.use.report(time.Now(), nil)
		return r != nil && !math.IsNaN(r.Seconds)
	})
}
