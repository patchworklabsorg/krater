package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func f64(v float64) *float64 { return &v }
func i64(v int64) *int64     { return &v }

func TestAMinuteKeepsTheMeanAndPeakOfEveryFigure(t *testing.T) {
	m := &Metrics{}
	t0 := time.Now()
	gpu := func(util float64, mem int64, temp, power float64) []gpuReading {
		return []gpuReading{{Vendor: "amd", Index: 0, Name: "AMD Instinct MI300X", Util: f64(util), MemUsed: i64(mem),
			MemTotal: i64(192 << 30), TempC: f64(temp), PowerW: f64(power), PowerCap: f64(750)}}
	}
	base := sample{cpuOK: true, cpuLimit: 8, throttledOK: true, memOK: true, memLimit: 16 << 30, limitOK: true,
		diskOK: true, diskTotal: 100, netOK: true}
	at := func(sec int, cpu, throttled time.Duration, mem, disk int64, in, out uint64, gpus []gpuReading) sample {
		s := base
		s.at, s.cpu, s.throttled, s.mem, s.diskUsed, s.netIn, s.netOut, s.gpus = t0.Add(time.Duration(sec)*time.Second), cpu, throttled, mem, disk, in, out, gpus
		return s
	}
	m.add(at(0, 0, 0, 1<<30, 4, 0, 0, gpu(20, 10<<30, 60, 200)))
	m.add(at(30, 90*time.Second, 6*time.Second, 3<<30, 5, 3000, 300, gpu(80, 30<<30, 70, 300)))
	last := at(60, 120*time.Second, 6*time.Second, 2<<30, 6, 3600, 1200, gpu(50, 20<<30, 65, 250))
	last.oom, last.oomOK = 1, true
	m.add(last)
	m.closeRecord()

	got := m.pending(10)
	if len(got) != 1 {
		t.Fatalf("records = %d, want 1", len(got))
	}
	r := got[0]
	if r.Seq != 1 || r.Samples != 3 || r.Seconds != 60 {
		t.Fatalf("seq %d samples %d seconds %v", r.Seq, r.Samples, r.Seconds)
	}
	// CPU: 90 s in the first 30 s (3 cores), 30 s in the next 30 s (1 core).
	if *r.CPUCores != 2 || *r.CPUPeakCores != 3 || *r.CPULimit != 8 || *r.CPUThrottledS != 6 {
		t.Fatalf("cpu mean %v peak %v of %v, throttled %v s", *r.CPUCores, *r.CPUPeakCores, *r.CPULimit, *r.CPUThrottledS)
	}
	if *r.MemBytes != 2<<30 || *r.MemPeak != 3<<30 || *r.MemLimit != 16<<30 || *r.OOMKills != 1 {
		t.Fatalf("memory mean %d peak %d limit %d oom %d", *r.MemBytes, *r.MemPeak, *r.MemLimit, *r.OOMKills)
	}
	if *r.DiskUsed != 5 || *r.DiskPeak != 6 || *r.DiskTotal != 100 {
		t.Fatalf("disk mean %d peak %d of %d", *r.DiskUsed, *r.DiskPeak, *r.DiskTotal)
	}
	// In: 3000 B in 30 s (100 B/s), then 600 in 30 s; out: 300, then 900 (30 B/s).
	if *r.NetIn != 3600 || *r.NetInBps != 60 || *r.NetInPeak != 100 || *r.NetOutBps != 20 || *r.NetOutPeak != 30 {
		t.Fatalf("net total %d, in %v/s peak %v, out %v/s peak %v", *r.NetIn, *r.NetInBps, *r.NetInPeak, *r.NetOutBps, *r.NetOutPeak)
	}
	g := r.GPUs[0]
	if g.Vendor != "amd" || g.Name != "AMD Instinct MI300X" || *g.Util != 50 || *g.UtilPeak != 80 ||
		*g.MemBytes != 20<<30 || *g.MemPeak != 30<<30 || *g.MemTotal != 192<<30 ||
		*g.TempC != 65 || *g.TempPeakC != 70 || *g.PowerW != 250 || *g.PowerPeakW != 300 || *g.PowerLimitW != 750 {
		t.Fatalf("gpu: %+v", g)
	}
}

func TestACPUOnlyMachineReportsEverythingButGPUs(t *testing.T) {
	m := &Metrics{}
	t0 := time.Now()
	m.add(sample{at: t0, cpu: 0, cpuOK: true, cpuLimit: 4, mem: 5, memOK: true})
	m.add(sample{at: t0.Add(time.Minute), cpu: 4 * time.Minute, cpuOK: true, cpuLimit: 4, mem: 7, memOK: true})
	m.closeRecord()
	r := m.pending(1)[0]
	if r.GPUs != nil || *r.CPUCores != 4 || *r.MemPeak != 7 {
		t.Fatalf("record %+v", r)
	}
	data, _ := json.Marshal(r)
	if strings.Contains(string(data), "gpus") {
		t.Fatalf("a CPU-only record mentions GPUs: %s", data)
	}
}

func TestEachRecordsCPUCoversItsWholeMinute(t *testing.T) {
	m := &Metrics{}
	t0 := time.Now()
	m.add(sample{at: t0, cpu: 0, cpuOK: true, cpuLimit: 4})
	m.add(sample{at: t0.Add(time.Minute), cpu: 60 * time.Second, cpuOK: true, cpuLimit: 4})
	m.closeRecord()
	// The next record starts from the last reading of this one, not from its own first sample.
	m.add(sample{at: t0.Add(90 * time.Second), cpu: 150 * time.Second, cpuOK: true, cpuLimit: 4})
	m.add(sample{at: t0.Add(2 * time.Minute), cpu: 240 * time.Second, cpuOK: true, cpuLimit: 4})
	m.closeRecord()
	got := m.pending(10)
	if *got[0].CPUCores != 1 || *got[1].CPUCores != 3 {
		t.Fatalf("cores %v then %v, want 1 then 3", *got[0].CPUCores, *got[1].CPUCores)
	}
	if got[1].Seconds != 60 {
		t.Fatalf("the second record covers %v s, want 60", got[1].Seconds)
	}
}

func TestACounterThatWentDownGivesNoCPUFigure(t *testing.T) {
	m := &Metrics{}
	t0 := time.Now()
	m.add(sample{at: t0, cpu: time.Hour, cpuOK: true, cpuLimit: 4})
	m.closeRecord()
	m.add(sample{at: t0.Add(time.Minute), cpu: time.Second, cpuOK: true, cpuLimit: 4}) // a new cgroup
	m.closeRecord()
	if got := m.pending(10); got[1].CPUCores != nil {
		t.Fatalf("cores = %v, want none", *got[1].CPUCores)
	}
}

func TestAFullRingKeepsTheNewestRecords(t *testing.T) {
	m := &Metrics{MaxRecords: 3}
	for i := 0; i < 5; i++ {
		m.add(sample{at: time.Now()})
		m.closeRecord()
	}
	got := m.pending(10)
	if len(got) != 3 || got[0].Seq != 3 || got[2].Seq != 5 {
		t.Fatalf("kept %+v", got)
	}
	m.ack(4)
	if got := m.pending(10); len(got) != 1 || got[0].Seq != 5 {
		t.Fatalf("after ack: %+v", got)
	}
}

func writeCgroup(t *testing.T, root, name, content string) {
	t.Helper()
	path := filepath.Join(root, name)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestReadsCgroupV2(t *testing.T) {
	root := t.TempDir()
	writeCgroup(t, root, "cgroup.controllers", "cpu memory\n")
	writeCgroup(t, root, "cpu.stat", "usage_usec 2500000\nuser_usec 2000000\n")
	writeCgroup(t, root, "cpu.max", "200000 100000\n")
	writeCgroup(t, root, "memory.current", "3000\n")
	writeCgroup(t, root, "memory.stat", "anon 1000\ninactive_file 1000\nactive_file 5\n")
	writeCgroup(t, root, "memory.max", "8000\n")
	writeCgroup(t, root, "memory.events", "low 0\nhigh 0\nmax 4\noom 2\noom_kill 2\n")
	var s sample
	(&cgroupReader{Root: root, numCPU: func() int { return 16 }}).read(&s)
	if !s.cpuOK || s.cpu != 2500*time.Millisecond || s.cpuLimit != 2 {
		t.Fatalf("cpu %v limit %v", s.cpu, s.cpuLimit)
	}
	if !s.memOK || s.mem != 2000 || s.memLimit != 8000 || s.oom != 2 {
		t.Fatalf("mem %d limit %d oom %d", s.mem, s.memLimit, s.oom)
	}
}

func TestWithNoMemoryLimitTheMachinesMemoryIsTheCeiling(t *testing.T) {
	root := t.TempDir()
	writeCgroup(t, root, "cgroup.controllers", "cpu memory\n")
	writeCgroup(t, root, "cpu.max", "max 100000\n")
	writeCgroup(t, root, "memory.current", "3000\n")
	writeCgroup(t, root, "memory.max", "max\n")
	writeCgroup(t, root, "meminfo", "MemTotal:       65536 kB\nMemFree:  1 kB\n")
	var s sample
	(&cgroupReader{Root: root, MemInfo: filepath.Join(root, "meminfo"), numCPU: func() int { return 6 }}).read(&s)
	if s.cpuLimit != 6 || s.memLimit != 65536*1024 || s.mem != 3000 {
		t.Fatalf("cpu limit %v mem %d limit %d", s.cpuLimit, s.mem, s.memLimit)
	}
}

func TestReadsCgroupV1(t *testing.T) {
	root := t.TempDir()
	writeCgroup(t, root, "cpu,cpuacct/cpuacct.usage", "4000000000\n")
	writeCgroup(t, root, "cpu,cpuacct/cpu.cfs_quota_us", "-1\n")
	writeCgroup(t, root, "cpu,cpuacct/cpu.cfs_period_us", "100000\n")
	writeCgroup(t, root, "memory/memory.usage_in_bytes", "5000\n")
	writeCgroup(t, root, "memory/memory.stat", "cache 9\ntotal_inactive_file 1000\n")
	writeCgroup(t, root, "memory/memory.limit_in_bytes", "9223372036854771712\n")
	writeCgroup(t, root, "memory/memory.oom_control", "oom_kill_disable 0\nunder_oom 0\noom_kill 3\n")
	var s sample
	(&cgroupReader{Root: root, numCPU: func() int { return 4 }}).read(&s)
	if s.cpu != 4*time.Second || s.cpuLimit != 4 || s.mem != 4000 || s.limitOK || s.oom != 3 {
		t.Fatalf("cpu %v limit %v mem %d limited %v oom %d", s.cpu, s.cpuLimit, s.mem, s.limitOK, s.oom)
	}
}

func TestWithoutACgroupThereAreNoHostWideNumbers(t *testing.T) {
	var s sample
	(&cgroupReader{Root: t.TempDir(), MemInfo: "/proc/meminfo"}).read(&s)
	if s.cpuOK || s.memOK || s.limitOK {
		t.Fatalf("read %+v from an empty cgroup", s)
	}
}

func TestParsesNvidiaSMIForEachGPU(t *testing.T) {
	gpus := parseNvidia("0, 97, 40000, 81920, 71, 312.45, 400.00, NVIDIA H100 80GB HBM3\n" +
		"1, 0, 1, 81920, 35, [N/A], [Not Supported], NVIDIA H100, with a comma\nbad line\n")
	if len(gpus) != 2 {
		t.Fatalf("gpus = %d", len(gpus))
	}
	if gpus[0].Vendor != "nvidia" || gpus[0].Name != "NVIDIA H100 80GB HBM3" || *gpus[0].Util != 97 ||
		*gpus[0].MemUsed != 40000<<20 || *gpus[0].MemTotal != 81920<<20 || *gpus[0].PowerW != 312.45 {
		t.Fatalf("gpu 0: %+v", gpus[0])
	}
	if gpus[1].Index != 1 || gpus[1].PowerW != nil || gpus[1].PowerCap != nil || *gpus[1].TempC != 35 ||
		gpus[1].Name != "NVIDIA H100, with a comma" {
		t.Fatalf("gpu 1: %+v", gpus[1])
	}
}

// amdCard writes card<n> as the amdgpu driver shows it in sysfs, with render node renderD<128+n>.
func amdCard(t *testing.T, drm string, n int) {
	t.Helper()
	device := filepath.Join(drm, "card"+strconv.Itoa(n), "device")
	files := map[string]string{
		"gpu_busy_percent": "87\n", "mem_info_vram_used": strconv.Itoa(60<<30) + "\n",
		"mem_info_vram_total": strconv.Itoa(192<<30) + "\n", "product_name": "AMD Instinct MI300X\n",
		"hwmon/hwmon3/temp1_input": "54000\n", "hwmon/hwmon3/power1_average": "512000000\n",
		"hwmon/hwmon3/power1_cap": "750000000\n", "drm/renderD" + strconv.Itoa(128+n) + "/dev": "226:128\n",
	}
	for name, content := range files {
		writeCgroup(t, device, name, content)
	}
	if err := os.MkdirAll(filepath.Join(drm, "drivers", "amdgpu"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(filepath.Join(drm, "drivers", "amdgpu"), filepath.Join(device, "driver")); err != nil {
		t.Fatal(err)
	}
}

func TestReadsTheContainersAMDGPUsFromSysfsAndNotTheHostsOthers(t *testing.T) {
	root := t.TempDir()
	drm, dev := filepath.Join(root, "drm"), filepath.Join(root, "dri")
	amdCard(t, drm, 0) // another renter's: its render node isn't in this container
	amdCard(t, drm, 1)
	writeCgroup(t, drm, "card1-DP-1/status", "disconnected\n")
	writeCgroup(t, dev, "renderD129", "")
	g := &GPUs{DRM: drm, Dev: dev}

	gpus := g.Read(context.Background())

	if len(gpus) != 1 {
		t.Fatalf("gpus = %+v, want only card1", gpus)
	}
	gpu := gpus[0]
	if gpu.Vendor != "amd" || gpu.Index != 0 || gpu.Name != "AMD Instinct MI300X" || *gpu.Util != 87 ||
		*gpu.MemUsed != 60<<30 || *gpu.MemTotal != 192<<30 || *gpu.TempC != 54 || *gpu.PowerW != 512 || *gpu.PowerCap != 750 {
		t.Fatalf("gpu %+v", gpu)
	}
}

func TestParsesXPUSMIDumpByItsHeaders(t *testing.T) {
	gpus := parseXPUDump("Timestamp, DeviceId, GPU Utilization (%), GPU Power (W), GPU Core Temperature (Celsius Degree), GPU Memory Used (MiB)\n" +
		"06:14:46.000,    0, 93.50, 410.20, 61.00, 40960.00\n" +
		"06:14:46.000,    1, N/A, 98.00, 40.00, 512.00\n")
	if len(gpus) != 2 {
		t.Fatalf("gpus = %+v", gpus)
	}
	if gpus[0].Vendor != "intel" || *gpus[0].Util != 93.5 || *gpus[0].PowerW != 410.2 || *gpus[0].TempC != 61 || *gpus[0].MemUsed != 40960<<20 {
		t.Fatalf("gpu 0 %+v", gpus[0])
	}
	if gpus[1].Index != 1 || gpus[1].Util != nil {
		t.Fatalf("gpu 1 %+v", gpus[1])
	}
}

func TestAMachineWithoutGPUToolsHasNoGPUsAndStopsAsking(t *testing.T) {
	calls := 0
	missing := func(context.Context) ([]byte, error) {
		calls++
		return nil, &exec.Error{Name: "nvidia-smi", Err: exec.ErrNotFound}
	}
	g := &GPUs{DRM: t.TempDir(), Dev: t.TempDir(), NvidiaSMI: missing, XPUSMI: missing}
	for i := 0; i < 3; i++ {
		if gpus := g.Read(context.Background()); gpus != nil {
			t.Fatalf("gpus = %+v", gpus)
		}
	}
	if calls != 2 {
		t.Fatalf("tools run %d times, want once each", calls)
	}
}

func TestGPUsCanBeReadFromSeveralGoroutines(t *testing.T) {
	var calls atomic.Int32
	missing := func(context.Context) ([]byte, error) {
		calls.Add(1)
		return nil, &exec.Error{Name: "xpu-smi", Err: exec.ErrNotFound}
	}
	g := &GPUs{DRM: t.TempDir(), Dev: t.TempDir(), NvidiaSMI: missing, XPUSMI: missing}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 20; j++ {
				g.Read(context.Background())
			}
		}()
	}
	wg.Wait()
	if n := calls.Load(); n < 2 || n > 16 {
		t.Fatalf("tools run %d times", n)
	}
}

// metricsKrater is a Krater whose /metrics fails as told, then takes the records.
type metricsKrater struct {
	mu      sync.Mutex
	fail    []string // what to do with each request, in order: "html502", "drop", "deny", "404"; then accept
	tries   int
	seqs    []int64
	ages    []float64
	boots   map[string]bool
	samples int
}

func (k *metricsKrater) handle(w http.ResponseWriter, r *http.Request) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.tries++
	if len(k.fail) > 0 {
		what := k.fail[0]
		k.fail = k.fail[1:]
		switch what {
		case "html502": // a proxy's page while Krater restarts
			w.Header().Set("Content-Type", "text/html")
			w.WriteHeader(http.StatusBadGateway)
			_, _ = w.Write([]byte("<html>502 Bad Gateway</html>"))
		case "drop": // the connection dies mid-request
			conn, _, _ := w.(http.Hijacker).Hijack()
			_ = conn.Close()
		case "deny":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte(`{"error":"This machine is no longer Krater's to run."}`))
		case "404":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusNotFound)
			_, _ = w.Write([]byte(`{"detail":"Not Found"}`))
		}
		return
	}
	var body struct {
		Boot    string         `json:"boot"`
		Records []metricRecord `json:"records"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || r.URL.Path != "/runner/v1/metrics" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if k.boots == nil {
		k.boots = map[string]bool{}
	}
	k.boots[body.Boot] = true
	for _, rec := range body.Records {
		k.seqs = append(k.seqs, rec.Seq)
		k.ages = append(k.ages, rec.AgeSeconds)
		k.samples += rec.Samples
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = w.Write([]byte(`{"accepted":1}`))
}

func fastMetrics() *Metrics {
	return &Metrics{
		GPU: func(context.Context) []gpuReading {
			return []gpuReading{{Vendor: "nvidia", Index: 0, Util: f64(50)}}
		},
		SampleEvery: 2 * time.Millisecond, RecordEvery: 10 * time.Millisecond, UploadEvery: 15 * time.Millisecond,
		MaxBackoff: 40 * time.Millisecond, OldKrater: time.Hour, MaxRecords: 1000, MaxBatch: 4,
	}
}

func TestMetricsHeldWhileKraterIsDownArriveOnceAndInOrder(t *testing.T) {
	k := &metricsKrater{fail: []string{"html502", "html502", "drop", "html502", "drop"}}
	server := httptest.NewServer(http.HandlerFunc(k.handle))
	defer server.Close()
	m := fastMetrics()
	api := &API{BaseURL: server.URL, Token: "tok", HTTP: server.Client()}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { m.Run(ctx, api); close(done) }()

	deadline := time.Now().Add(5 * time.Second)
	for {
		k.mu.Lock()
		n, tries := len(k.seqs), k.tries
		k.mu.Unlock()
		if n >= 20 && tries > 6 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("only %d records after %d tries", n, tries)
		}
		time.Sleep(5 * time.Millisecond)
	}
	cancel()
	<-done

	k.mu.Lock()
	defer k.mu.Unlock()
	for i, seq := range k.seqs {
		if seq != int64(i+1) {
			t.Fatalf("records arrived as %v: want 1, 2, 3, ... with none missing or repeated", k.seqs)
		}
	}
	if len(k.boots) != 1 {
		t.Fatalf("boots = %v", k.boots)
	}
	// The first records waited through the outage, and say so.
	if k.ages[0] <= k.ages[len(k.ages)-1] {
		t.Fatalf("ages %v: the held records should be the oldest", k.ages)
	}
}

func TestADeniedTokenEndsTheMetrics(t *testing.T) {
	k := &metricsKrater{fail: []string{"deny"}}
	server := httptest.NewServer(http.HandlerFunc(k.handle))
	defer server.Close()
	m := fastMetrics()
	done := make(chan struct{})
	go func() {
		m.Run(context.Background(), &API{BaseURL: server.URL, Token: "tok", HTTP: server.Client()})
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the metrics kept going after Krater refused the token")
	}
}

func TestAnOlderKraterIsAskedRarely(t *testing.T) {
	k := &metricsKrater{fail: []string{"404", "404", "404"}}
	server := httptest.NewServer(http.HandlerFunc(k.handle))
	defer server.Close()
	m := fastMetrics() // OldKrater: an hour
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	m.Run(ctx, &API{BaseURL: server.URL, Token: "tok", HTTP: server.Client()})
	k.mu.Lock()
	defer k.mu.Unlock()
	if k.tries != 1 {
		t.Fatalf("tries = %d, want 1 (then wait for OldKrater)", k.tries)
	}
	if len(m.pending(1)) == 0 {
		t.Fatal("the records were dropped; keep them for when Krater takes them")
	}
}

func TestAJobSendsItsLastMinuteBeforeReportingItsExit(t *testing.T) {
	f := newFakeKrater(t)
	f.command = `sleep 0.2; exit 137`
	cfg := f.cfg(t)
	m := fastMetrics()
	m.RecordEvery, m.UploadEvery = time.Hour, time.Hour // only Final can send anything
	cfg.Metrics = m

	code, err := Run(context.Background(), cfg, http.DefaultClient, http.DefaultClient, noGPU)

	if err != nil || code != 137 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.calls) != 2 || f.calls[0] != "metrics:1" || f.calls[1] != "exit" {
		t.Fatalf("calls = %v, want the last minute's record, then the exit", f.calls)
	}
}

func TestTheHostsRootCgroupIsNotTheContainers(t *testing.T) {
	root := t.TempDir()
	writeCgroup(t, root, "cgroup.controllers", "cpu memory\n")
	writeCgroup(t, root, "cpu.stat", "usage_usec 999999999999\n") // every renter's CPU time
	var s sample
	(&cgroupReader{Root: root, numCPU: func() int { return 64 }}).read(&s)
	if s.cpuOK || s.memOK {
		t.Fatalf("read the host's root cgroup as the container's: %+v", s)
	}
}

// TestReadsTheRealCgroup runs only with KRATER_REAL_CGROUP=1, inside a container started with --cpus=1.5
// --memory=700m: it checks the reader against a real kernel, not files written by a test.
func TestReadsTheRealCgroup(t *testing.T) {
	if os.Getenv("KRATER_REAL_CGROUP") != "1" {
		t.Skip("set KRATER_REAL_CGROUP=1 in a container with --cpus=1.5 --memory=700m")
	}
	cg := &cgroupReader{Root: "/sys/fs/cgroup", MemInfo: "/proc/meminfo"}
	var before, after sample
	cg.read(&before)
	start := time.Now()
	for time.Since(start) < 2*time.Second { // keep one core busy
	}
	cg.read(&after)
	busy := (after.cpu - before.cpu).Seconds()
	t.Logf("cpu %.2f s busy in 2 s, limit %.2f cores, memory %d of %d, oom kills %d",
		busy, after.cpuLimit, after.mem, after.memLimit, after.oom)
	if !after.cpuOK || after.cpuLimit != 1.5 || busy < 1.5 || busy > 3.1 {
		t.Fatalf("cpu: ok %v, limit %v, busy %.2f s", after.cpuOK, after.cpuLimit, busy)
	}
	if !after.memOK || after.memLimit != 700<<20 || after.mem <= 0 || !after.oomOK {
		t.Fatalf("memory: ok %v, %d of %d, oom ok %v", after.memOK, after.mem, after.memLimit, after.oomOK)
	}
}

func TestARecordIsMadeEveryMinuteNotEveryMinuteAndASample(t *testing.T) {
	m := &Metrics{SampleEvery: 15 * time.Second, RecordEvery: time.Minute}
	t0 := time.Now()
	var closedAt []int
	for sec := 0; sec <= 240; sec += 15 {
		at := t0.Add(time.Duration(sec) * time.Second)
		m.add(sample{at: at, cpu: time.Duration(sec) * time.Second, cpuOK: true, cpuLimit: 4})
		if m.recordDue(at) {
			m.closeRecord()
			closedAt = append(closedAt, sec)
		}
	}
	if got, want := closedAt, []int{60, 120, 180, 240}; len(got) != len(want) || got[0] != 60 || got[3] != 240 {
		t.Fatalf("records closed at %v seconds, want %v", got, want)
	}
	for _, r := range m.ring {
		if r.Seconds != 60 {
			t.Fatalf("record %d spans %v seconds, want 60", r.Seq, r.Seconds)
		}
	}
}

func TestTheRunnersTransfersArePartOfASandboxedJobsNetwork(t *testing.T) {
	net := withTransfers(func() (uint64, uint64, bool) { return 10, 20, true },
		func() []areaTotal { return []areaTotal{{"checkpoints", 1, 200}, {"inputs", 3000, 0}} })
	if in, out, ok := net(); in != 3011 || out != 220 || !ok {
		t.Errorf("%d in, %d out, %v", in, out, ok)
	}
}

// A sandboxed job's disk comes from the count that its disk watch makes anyway, not from the file system.
func TestADisksOwnCountIsUsedForTheMetrics(t *testing.T) {
	m := &Metrics{DiskPath: "/", Disk: func() (int64, int64, bool) { return 7, 100, true }}
	if s := m.read(context.Background(), &cgroupReader{}); !s.diskOK || s.diskUsed != 7 || s.diskTotal != 100 {
		t.Errorf("disk: %d of %d, %v", s.diskUsed, s.diskTotal, s.diskOK)
	}
	m.Disk = func() (int64, int64, bool) { return 0, 100, false }
	if s := m.read(context.Background(), &cgroupReader{}); s.diskOK {
		t.Error("a disk before the first count")
	}
}
