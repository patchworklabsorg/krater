package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"math"
	mrand "math/rand"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Metrics records the machine's resource use for its team to read on the job's page in Krater: CPU and memory (with
// the kernel's out-of-memory kills), each GPU's use, memory, temperature and power, the disk, and the network totals.
//
// It samples every SampleEvery and folds a minute of samples into one record: means, and peaks where a peak is what
// ends a job (memory and VRAM). Records wait in a ring until Krater has them. The uploader sends the backlog every
// minute, oldest first, and drops records only after Krater answered 2xx. While Krater is unreachable it keeps them
// (MaxRecords: a day of them; past that the oldest go) and tries again after longer and longer pauses, with jitter so
// that a Krater coming back isn't hit by every machine at once. It logs once when uploads start failing and once when
// they work again, not on every try.
//
// Nothing here touches the heartbeat, which decides stops, saves and SSH keys (box.go): a backlog must never delay
// it. Metrics are for people to read; Krater bills and stops nothing on them.
//
// CPU and memory come from the container's own cgroup. In a Vast container /proc/stat and /proc/meminfo describe the
// whole host, other renters included, so when the cgroup can't be read the record leaves them out instead.
type Metrics struct {
	Cgroup   string                                 // the container's cgroup mount, /sys/fs/cgroup
	MemInfo  string                                 // /proc/meminfo: only for the memory limit when the cgroup has none
	DiskPath string                                 // statfs'd for the disk; blank: no disk numbers
	GPU      func(ctx context.Context) []gpuReading // nil: no GPU numbers
	Net      func() (uint64, uint64, bool)          // the container's network totals (netcount.go); nil: none

	SampleEvery time.Duration // 15 s
	RecordEvery time.Duration // a minute
	UploadEvery time.Duration // a minute: the pause between uploads while Krater answers
	MaxBackoff  time.Duration // the longest pause after failures (10 min)
	OldKrater   time.Duration // the pause after Krater says it has no /metrics (a release rolled back): 30 min
	MaxRecords  int           // the most records kept for Krater (a day of them)
	MaxBatch    int           // the most records in one upload

	mu       sync.Mutex
	acc      accumulator
	prevCPU  *cpuMark // the last CPU reading of the record before, so each record's CPU covers its whole minute
	ring     []metricRecord
	seq      int64
	dropped  int // records dropped from a full ring since the last upload that worked
	bootOnce sync.Once
	boot     string
}

// NewMetrics returns the runner's Metrics with its production settings.
func NewMetrics(gpu func(ctx context.Context) []gpuReading, net func() (uint64, uint64, bool)) *Metrics {
	return &Metrics{
		Cgroup: "/sys/fs/cgroup", MemInfo: "/proc/meminfo", DiskPath: "/", GPU: gpu, Net: net,
		SampleEvery: 15 * time.Second, RecordEvery: time.Minute, UploadEvery: time.Minute,
		MaxBackoff: 10 * time.Minute, OldKrater: 30 * time.Minute, MaxRecords: 24 * 60, MaxBatch: 120,
	}
}

// gpuReading is one GPU in one nvidia-smi sample; a nil field is one nvidia-smi didn't give ("[N/A]").
type gpuReading struct {
	Index    int
	Util     *float64
	MemUsed  *int64 // bytes
	MemTotal *int64 // bytes
	TempC    *float64
	PowerW   *float64
	PowerCap *float64
}

// sample is one reading of everything. CPU time is the cgroup's running total.
type sample struct {
	at        time.Time
	cpu       time.Duration
	cpuOK     bool
	cpuLimit  float64 // cores this container may use
	mem       int64   // the working set: usage less inactive file cache, as `docker stats` counts it
	memOK     bool
	memLimit  int64
	limitOK   bool
	oom       int64 // out-of-memory kills in the container so far
	oomOK     bool
	diskUsed  int64
	diskTotal int64
	diskOK    bool
	netIn     uint64
	netOut    uint64
	netOK     bool
	gpus      []gpuReading
}

type cpuMark struct {
	at    time.Time
	usage time.Duration
}

// metricRecord is one minute, as sent to Krater. `AgeSeconds` is filled in as it is sent: how long ago the minute
// ended, so that Krater dates it by its own clock and a machine's wrong clock doesn't matter.
type metricRecord struct {
	Seq        int64       `json:"seq"`
	AgeSeconds float64     `json:"age_seconds"`
	Seconds    float64     `json:"seconds"`
	Samples    int         `json:"samples"`
	CPUCores   *float64    `json:"cpu_cores,omitempty"` // cores busy, on average
	CPULimit   *float64    `json:"cpu_limit,omitempty"` // cores the container may use
	MemBytes   *int64      `json:"mem_bytes,omitempty"` // mean working set
	MemPeak    *int64      `json:"mem_peak_bytes,omitempty"`
	MemLimit   *int64      `json:"mem_limit_bytes,omitempty"`
	OOMKills   *int64      `json:"oom_kills,omitempty"`
	DiskUsed   *int64      `json:"disk_used_bytes,omitempty"`
	DiskTotal  *int64      `json:"disk_total_bytes,omitempty"`
	NetIn      *uint64     `json:"net_in_bytes,omitempty"`
	NetOut     *uint64     `json:"net_out_bytes,omitempty"`
	GPUs       []gpuRecord `json:"gpus,omitempty"`
	end        time.Time
}

type gpuRecord struct {
	Index       int      `json:"index"`
	Util        *float64 `json:"util,omitempty"` // mean
	MemBytes    *int64   `json:"mem_bytes,omitempty"`
	MemPeak     *int64   `json:"mem_peak_bytes,omitempty"`
	MemTotal    *int64   `json:"mem_total_bytes,omitempty"`
	TempC       *float64 `json:"temp_c,omitempty"`  // highest
	PowerW      *float64 `json:"power_w,omitempty"` // mean
	PowerLimitW *float64 `json:"power_limit_w,omitempty"`
}

// accumulator gathers the samples of the record being built.
type accumulator struct {
	start, last         time.Time
	n                   int
	lastCPU             *cpuMark
	cpuLimit            float64
	memSum              float64
	memN                int
	memPeak             int64
	memLimit            int64
	limitOK             bool
	oom                 int64
	oomOK               bool
	diskUsed, diskTotal int64
	diskOK              bool
	netIn, netOut       uint64
	netOK               bool
	gpus                map[int]*gpuAcc
}

type gpuAcc struct {
	utilSum, powerSum  float64
	utilN, powerN      int
	memSum             float64
	memN               int
	memPeak, memTotal  int64
	memTotalOK         bool
	temp, powerCap     float64
	tempOK, powerCapOK bool
}

// add folds one sample into the record being built.
func (m *Metrics) add(s sample) {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := &m.acc
	if a.n == 0 {
		a.start = s.at
		a.gpus = map[int]*gpuAcc{}
	}
	a.n++
	a.last = s.at
	if s.cpuOK {
		a.lastCPU = &cpuMark{at: s.at, usage: s.cpu}
		a.cpuLimit = s.cpuLimit
		if m.prevCPU == nil {
			m.prevCPU = &cpuMark{at: s.at, usage: s.cpu} // the very first reading: the start of the first record
		}
	}
	if s.memOK {
		a.memSum += float64(s.mem)
		a.memN++
		a.memPeak = max(a.memPeak, s.mem)
	}
	if s.limitOK {
		a.memLimit, a.limitOK = s.memLimit, true
	}
	if s.oomOK {
		a.oom, a.oomOK = s.oom, true
	}
	if s.diskOK {
		a.diskUsed, a.diskTotal, a.diskOK = s.diskUsed, s.diskTotal, true
	}
	if s.netOK {
		a.netIn, a.netOut, a.netOK = s.netIn, s.netOut, true
	}
	for _, g := range s.gpus {
		acc := a.gpus[g.Index]
		if acc == nil {
			acc = &gpuAcc{}
			a.gpus[g.Index] = acc
		}
		if g.Util != nil {
			acc.utilSum += *g.Util
			acc.utilN++
		}
		if g.MemUsed != nil {
			acc.memSum += float64(*g.MemUsed)
			acc.memN++
			acc.memPeak = max(acc.memPeak, *g.MemUsed)
		}
		if g.MemTotal != nil {
			acc.memTotal, acc.memTotalOK = *g.MemTotal, true
		}
		if g.TempC != nil && (!acc.tempOK || *g.TempC > acc.temp) {
			acc.temp, acc.tempOK = *g.TempC, true
		}
		if g.PowerW != nil {
			acc.powerSum += *g.PowerW
			acc.powerN++
		}
		if g.PowerCap != nil {
			acc.powerCap, acc.powerCapOK = *g.PowerCap, true
		}
	}
}

// closeRecord turns the samples gathered so far into a record for Krater (none when there were none).
func (m *Metrics) closeRecord() {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.acc
	if a.n == 0 {
		return
	}
	m.acc = accumulator{}
	m.seq++
	r := metricRecord{Seq: m.seq, Samples: a.n, end: a.last}
	r.Seconds = a.last.Sub(a.start).Seconds()
	if a.lastCPU != nil && m.prevCPU != nil {
		wall := a.lastCPU.at.Sub(m.prevCPU.at).Seconds()
		used := a.lastCPU.usage - m.prevCPU.usage
		// A counter that went down is a new cgroup (the container restarted): this minute has no CPU figure.
		if wall > 0 && used >= 0 {
			cores := used.Seconds() / wall
			r.CPUCores = &cores
			r.Seconds = max(r.Seconds, wall)
		}
		limit := a.cpuLimit
		r.CPULimit = &limit
		m.prevCPU = a.lastCPU
	}
	if a.memN > 0 {
		mean := int64(a.memSum / float64(a.memN))
		peak := a.memPeak
		r.MemBytes, r.MemPeak = &mean, &peak
	}
	if a.limitOK {
		limit := a.memLimit
		r.MemLimit = &limit
	}
	if a.oomOK {
		oom := a.oom
		r.OOMKills = &oom
	}
	if a.diskOK {
		used, total := a.diskUsed, a.diskTotal
		r.DiskUsed, r.DiskTotal = &used, &total
	}
	if a.netOK {
		in, out := a.netIn, a.netOut
		r.NetIn, r.NetOut = &in, &out
	}
	indexes := make([]int, 0, len(a.gpus))
	for i := range a.gpus {
		indexes = append(indexes, i)
	}
	sort.Ints(indexes)
	for _, i := range indexes {
		g := a.gpus[i]
		rec := gpuRecord{Index: i}
		if g.utilN > 0 {
			util := g.utilSum / float64(g.utilN)
			rec.Util = &util
		}
		if g.memN > 0 {
			mean, peak := int64(g.memSum/float64(g.memN)), g.memPeak
			rec.MemBytes, rec.MemPeak = &mean, &peak
		}
		if g.memTotalOK {
			total := g.memTotal
			rec.MemTotal = &total
		}
		if g.tempOK {
			temp := g.temp
			rec.TempC = &temp
		}
		if g.powerN > 0 {
			power := g.powerSum / float64(g.powerN)
			rec.PowerW = &power
		}
		if g.powerCapOK {
			limit := g.powerCap
			rec.PowerLimitW = &limit
		}
		r.GPUs = append(r.GPUs, rec)
	}
	m.ring = append(m.ring, r)
	if over := len(m.ring) - m.maxRecords(); over > 0 {
		if m.dropped == 0 {
			logf("Krater has been unreachable for a while: dropping the oldest metrics to keep the newest %d minutes", m.maxRecords())
		}
		m.dropped += over
		m.ring = append([]metricRecord(nil), m.ring[over:]...)
	}
}

func (m *Metrics) maxRecords() int {
	if m.MaxRecords <= 0 {
		return 24 * 60
	}
	return m.MaxRecords
}

// pending returns up to `limit` of the oldest records, each with its age as of now.
func (m *Metrics) pending(limit int) []metricRecord {
	m.mu.Lock()
	defer m.mu.Unlock()
	n := min(limit, len(m.ring))
	out := make([]metricRecord, n)
	copy(out, m.ring[:n])
	for i := range out {
		out[i].AgeSeconds = max(time.Since(out[i].end).Seconds(), 0)
	}
	return out
}

// ack drops the records Krater has, up to `seq`. Records the ring dropped meanwhile are already gone.
func (m *Metrics) ack(seq int64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	i := 0
	for i < len(m.ring) && m.ring[i].Seq <= seq {
		i++
	}
	m.ring = append([]metricRecord(nil), m.ring[i:]...)
}

func (m *Metrics) held() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.ring)
}

// bootID tells this run of the runner from another on the same machine (a restart begins its seq again).
func (m *Metrics) bootID() string {
	m.bootOnce.Do(func() {
		b := make([]byte, 8)
		_, _ = rand.Read(b)
		m.boot = hex.EncodeToString(b)
	})
	return m.boot
}

// Final records the minute so far and sends what Krater doesn't have yet. A job calls it just before it reports its
// exit: Krater soon refuses the token after that, and a job's last minute is when it runs out of memory. A regular
// upload running at the same time is harmless: Krater stores a record once, however often it arrives.
func (m *Metrics) Final(ctx context.Context, api *API) {
	if m == nil {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	m.add(m.read(ctx, &cgroupReader{Root: m.Cgroup, MemInfo: m.MemInfo}))
	m.closeRecord()
	if _, err := m.flush(ctx, api); err != nil && ctx.Err() == nil {
		logf("could not send the last metrics: %v", err)
	}
}

// Run samples and uploads until Krater refuses the token or ctx ends.
func (m *Metrics) Run(ctx context.Context, api *API) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	go m.sampleLoop(ctx)
	m.uploadLoop(ctx, api)
}

func (m *Metrics) sampleLoop(ctx context.Context) {
	cg := &cgroupReader{Root: m.Cgroup, MemInfo: m.MemInfo}
	ticker := time.NewTicker(m.SampleEvery)
	defer ticker.Stop()
	for {
		s := m.read(ctx, cg)
		if ctx.Err() != nil {
			return
		}
		m.add(s)
		m.mu.Lock()
		due := m.acc.n > 0 && s.at.Sub(m.acc.start) >= m.RecordEvery-m.SampleEvery/2
		m.mu.Unlock()
		if due {
			m.closeRecord()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// read takes one sample of everything this machine can report.
func (m *Metrics) read(ctx context.Context, cg *cgroupReader) sample {
	var s sample
	cg.read(&s)
	s.at = time.Now() // after the CPU counter: CPU use is counter over time, and the two belong together
	if m.DiskPath != "" {
		var st syscall.Statfs_t
		if err := syscall.Statfs(m.DiskPath, &st); err == nil {
			size := int64(st.Bsize)
			s.diskTotal = int64(st.Blocks) * size
			s.diskUsed = s.diskTotal - int64(st.Bfree)*size
			s.diskOK = s.diskTotal > 0
		}
	}
	if m.Net != nil {
		s.netIn, s.netOut, s.netOK = m.Net()
	}
	if m.GPU != nil {
		s.gpus = m.GPU(ctx)
	}
	return s
}

// uploadLoop sends the backlog every UploadEvery while Krater takes it, and backs off while it doesn't.
func (m *Metrics) uploadLoop(ctx context.Context, api *API) {
	wait := m.UploadEvery
	backoff := time.Duration(0)
	var failingSince time.Time
	for {
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
		sent, err := m.flush(ctx, api)
		var denied *ErrDenied
		switch {
		case errors.As(err, &denied):
			logf("Krater no longer takes this machine's metrics: %v", err)
			return
		case ctx.Err() != nil:
			return
		case err == nil:
			if !failingSince.IsZero() {
				logf("metrics reach Krater again: sent %d minutes held since %s", sent, failingSince.UTC().Format("15:04:05Z"))
			}
			m.mu.Lock()
			m.dropped = 0
			m.mu.Unlock()
			failingSince, backoff, wait = time.Time{}, 0, m.UploadEvery
		default:
			if failingSince.IsZero() {
				failingSince = time.Now()
				logf("can't upload metrics (%v); keeping them and trying again", err)
			}
			if errors.Is(err, errUnknownEndpoint) {
				backoff = m.OldKrater
			} else {
				backoff = min(max(backoff*2, m.UploadEvery), m.MaxBackoff)
			}
			wait = jitter(backoff)
		}
	}
}

// jitter returns d give or take a fifth, so machines that lost Krater together don't all come back at once.
func jitter(d time.Duration) time.Duration {
	if d <= 0 {
		return d
	}
	return d - d/5 + time.Duration(mrand.Int63n(int64(d)*2/5+1))
}

// flush sends the backlog in batches, oldest first, and returns how many records Krater took.
func (m *Metrics) flush(ctx context.Context, api *API) (int, error) {
	sent := 0
	batch := m.MaxBatch
	if batch <= 0 {
		batch = 120
	}
	for {
		records := m.pending(batch)
		if len(records) == 0 {
			return sent, nil
		}
		postCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
		err := api.Metrics(postCtx, m.bootID(), records)
		cancel()
		if err != nil {
			return sent, err
		}
		m.ack(records[len(records)-1].Seq)
		sent += len(records)
	}
}

// cgroupReader reads the container's own CPU and memory from its cgroup, v2 or v1.
type cgroupReader struct {
	Root    string
	MemInfo string
	numCPU  func() int // runtime.NumCPU: the CPUs this process may run on (the cpuset)
}

func (c *cgroupReader) read(s *sample) {
	if c.Root == "" {
		return
	}
	cpus := runtime.NumCPU()
	if c.numCPU != nil {
		cpus = c.numCPU()
	}
	s.cpuLimit = float64(cpus)
	if fileExists(filepath.Join(c.Root, "cgroup.controllers")) {
		c.readV2(s)
	} else {
		c.readV1(s)
	}
	if s.memOK && !s.limitOK && c.MemInfo != "" {
		// No cgroup limit: the machine's memory is the ceiling. Only the limit comes from here, never the use.
		if kb, ok := keyedValue(c.MemInfo, "MemTotal:"); ok {
			s.memLimit, s.limitOK = kb*1024, true
		}
	}
}

func (c *cgroupReader) readV2(s *sample) {
	// Without a cgroup namespace of its own the container sees the host's root cgroup here, whose cpu.stat counts the
	// whole host. The root has no memory.current, so a cgroup without it is not trusted for anything.
	if !fileExists(filepath.Join(c.Root, "memory.current")) {
		return
	}
	if usec, ok := keyedValue(filepath.Join(c.Root, "cpu.stat"), "usage_usec"); ok {
		s.cpu, s.cpuOK = time.Duration(usec)*time.Microsecond, true
	}
	if fields := strings.Fields(readTrim(filepath.Join(c.Root, "cpu.max"))); len(fields) == 2 && fields[0] != "max" {
		quota, err1 := strconv.ParseFloat(fields[0], 64)
		period, err2 := strconv.ParseFloat(fields[1], 64)
		if err1 == nil && err2 == nil && quota > 0 && period > 0 {
			s.cpuLimit = math.Min(s.cpuLimit, quota/period)
		}
	}
	if current, ok := intFile(filepath.Join(c.Root, "memory.current")); ok {
		inactive, _ := keyedValue(filepath.Join(c.Root, "memory.stat"), "inactive_file")
		s.mem, s.memOK = max(current-inactive, 0), true
	}
	if limit, ok := intFile(filepath.Join(c.Root, "memory.max")); ok && limit > 0 {
		s.memLimit, s.limitOK = limit, true
	}
	if oom, ok := keyedValue(filepath.Join(c.Root, "memory.events"), "oom_kill"); ok {
		s.oom, s.oomOK = oom, true
	}
}

func (c *cgroupReader) readV1(s *sample) {
	for _, dir := range []string{"cpuacct", "cpu,cpuacct", "cpuacct,cpu"} {
		if ns, ok := intFile(filepath.Join(c.Root, dir, "cpuacct.usage")); ok {
			s.cpu, s.cpuOK = time.Duration(ns), true
			break
		}
	}
	for _, dir := range []string{"cpu", "cpu,cpuacct", "cpuacct,cpu"} {
		quota, ok1 := intFile(filepath.Join(c.Root, dir, "cpu.cfs_quota_us"))
		period, ok2 := intFile(filepath.Join(c.Root, dir, "cpu.cfs_period_us"))
		if ok1 && ok2 {
			if quota > 0 && period > 0 {
				s.cpuLimit = math.Min(s.cpuLimit, float64(quota)/float64(period))
			}
			break
		}
	}
	mem := filepath.Join(c.Root, "memory")
	if usage, ok := intFile(filepath.Join(mem, "memory.usage_in_bytes")); ok {
		inactive, _ := keyedValue(filepath.Join(mem, "memory.stat"), "total_inactive_file")
		s.mem, s.memOK = max(usage-inactive, 0), true
	}
	// v1 has no "max": an unlimited cgroup shows a number near 2^63.
	if limit, ok := intFile(filepath.Join(mem, "memory.limit_in_bytes")); ok && limit > 0 && limit < 1<<60 {
		s.memLimit, s.limitOK = limit, true
	}
	if oom, ok := keyedValue(filepath.Join(mem, "memory.oom_control"), "oom_kill"); ok {
		s.oom, s.oomOK = oom, true
	}
}

func fileExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}

func readTrim(path string) string {
	data, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	return strings.TrimSpace(string(data))
}

// intFile reads a file holding one integer; "max" (no limit) and anything else unreadable are false.
func intFile(path string) (int64, bool) {
	v, err := strconv.ParseInt(readTrim(path), 10, 64)
	return v, err == nil
}

// keyedValue finds the line "key value" (or "key: value kB") in a file and returns the value.
func keyedValue(path, key string) (int64, bool) {
	f, err := os.Open(path)
	if err != nil {
		return 0, false
	}
	defer f.Close()
	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		if len(fields) >= 2 && fields[0] == key {
			v, err := strconv.ParseInt(fields[1], 10, 64)
			return v, err == nil
		}
	}
	return 0, false
}

// nvidiaSMITimeout bounds an nvidia-smi call: it hangs when the driver is wedged, and nothing must wait on it forever.
const nvidiaSMITimeout = 10 * time.Second

const gpuQuery = "index,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit"

// nvidiaGPUs reads every GPU's numbers with one nvidia-smi call; none when nvidia-smi isn't usable.
func nvidiaGPUs(ctx context.Context) []gpuReading {
	ctx, cancel := context.WithTimeout(ctx, nvidiaSMITimeout)
	defer cancel()
	out, err := exec.CommandContext(ctx, "nvidia-smi", "--query-gpu="+gpuQuery, "--format=csv,noheader,nounits").Output()
	if err != nil {
		return nil
	}
	return parseGPUs(string(out))
}

func parseGPUs(s string) []gpuReading {
	var gpus []gpuReading
	for _, line := range strings.Split(strings.TrimSpace(s), "\n") {
		fields := strings.Split(line, ",")
		if len(fields) != 7 {
			continue
		}
		index, err := strconv.Atoi(strings.TrimSpace(fields[0]))
		if err != nil {
			continue
		}
		mib := func(f string) *int64 {
			if v := number(f); v != nil {
				b := int64(*v * 1024 * 1024)
				return &b
			}
			return nil
		}
		gpus = append(gpus, gpuReading{
			Index: index, Util: number(fields[1]), MemUsed: mib(fields[2]), MemTotal: mib(fields[3]),
			TempC: number(fields[4]), PowerW: number(fields[5]), PowerCap: number(fields[6]),
		})
	}
	return gpus
}

// number parses one nvidia-smi field; "[N/A]", "[Not Supported]" and the like are nil.
func number(field string) *float64 {
	v, err := strconv.ParseFloat(strings.TrimSpace(field), 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return nil
	}
	return &v
}
