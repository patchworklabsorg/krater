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
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Metrics records the machine's resource use for its team to read on the job's page in Krater: CPU (and how long the
// container's CPU quota held it back), memory with the kernel's out-of-memory kills, the disk, the network's
// throughput and how much of it was the runner's own restores and saves (transfers.go), and each GPU's use, memory,
// temperature and power, NVIDIA, AMD or Intel (gpus.go). A CPU-only machine reports all of it but the GPUs.
//
// A sandboxed job's network figures are its own links' and the runner's restores and saves, which don't go over those
// (withTransfers).
//
// It samples every SampleEvery and folds a minute of samples into one record that keeps the mean and the peak of
// every figure: for a level (memory, disk, a GPU's use) the mean and highest of the samples; for a running total
// (CPU time, bytes sent) the mean rate over the minute and the highest rate between two samples. Records wait in a
// ring until Krater has them. The uploader sends the backlog every minute, oldest first, and drops records only after
// Krater answered 2xx. While Krater is unreachable it keeps them (MaxRecords: a day of them; past that the oldest
// go) and tries again after longer and longer pauses, with jitter so that a Krater coming back isn't hit by every
// machine at once. It logs once when uploads start failing and once when they work again, not on every try.
//
// Nothing here touches the heartbeat, which decides stops, saves and SSH keys (box.go): a backlog must never delay
// it. Metrics are for people to read; Krater bills and stops nothing on them.
//
// CPU and memory come from the container's own cgroup. In a Vast container /proc/stat and /proc/meminfo describe the
// whole host, other renters included, so when the cgroup can't be read the record leaves them out instead.
type Metrics struct {
	Cgroup   string // the container's cgroup mount, /sys/fs/cgroup
	MemInfo  string // /proc/meminfo: only for the memory limit when the cgroup has none
	DiskPath string // statfs'd for the disk; blank: no disk numbers
	// Disk, when set, is asked for the disk instead. It must not count files: that can take a minute.
	Disk func() (used, total int64, ok bool)
	GPU  func(ctx context.Context) []gpuReading // nil: no GPU numbers
	Net  func() (uint64, uint64, bool)          // the container's network totals (netcount.go); nil: none
	Sync func() []areaTotal                     // the runner's own storage bytes by area (transfers.go); nil: none

	SampleEvery time.Duration // 15 s
	RecordEvery time.Duration // a minute
	UploadEvery time.Duration // a minute: the pause between uploads while Krater answers
	MaxBackoff  time.Duration // the longest pause after failures (10 min)
	OldKrater   time.Duration // the pause after Krater says it has no /metrics (a release rolled back): 30 min
	MaxRecords  int           // the most records kept for Krater (a day of them)
	MaxBatch    int           // the most records in one upload

	mu sync.Mutex
	// The running totals, across records: each record's rates start where the last one's ended.
	cpu, throttled, netIn, netOut counter
	syncs                         map[string]*syncState
	lastSampleAt                  time.Time
	recordFrom                    time.Time // where the last record ended: the next one's rates start there
	acc                           accumulator
	ring                          []metricRecord
	seq                           int64
	dropped                       int // records dropped from a full ring since the last upload that worked
	bootOnce                      sync.Once
	boot                          string
}

// NewMetrics returns the runner's Metrics with its production settings.
func NewMetrics(gpu func(ctx context.Context) []gpuReading, net func() (uint64, uint64, bool)) *Metrics {
	return &Metrics{
		Cgroup: "/sys/fs/cgroup", MemInfo: "/proc/meminfo", DiskPath: "/", GPU: gpu, Net: net, Sync: transfers.Totals,
		SampleEvery: 15 * time.Second, RecordEvery: time.Minute, UploadEvery: time.Minute,
		MaxBackoff: 10 * time.Minute, OldKrater: 30 * time.Minute, MaxRecords: 24 * 60, MaxBatch: 120,
	}
}

// withTransfers adds the runner's own restores and saves to a job's network totals, for a runner that is outside the
// job's network: in every record they are a part of the network figures.
func withTransfers(net func() (in, out uint64, ok bool), moved func() []areaTotal) func() (uint64, uint64, bool) {
	return func() (uint64, uint64, bool) {
		in, out, ok := net()
		for _, area := range moved() {
			in, out = in+area.In, out+area.Out
		}
		return in, out, ok
	}
}

// sample is one reading of everything. CPU and throttled time are the cgroup's running totals.
type sample struct {
	at          time.Time
	cpu         time.Duration
	cpuOK       bool
	cpuLimit    float64 // cores this container may use
	throttled   time.Duration
	throttledOK bool
	mem         int64 // the working set: usage less inactive file cache, as `docker stats` counts it
	memOK       bool
	memLimit    int64
	limitOK     bool
	oom         int64 // out-of-memory kills in the container so far
	oomOK       bool
	diskUsed    int64
	diskTotal   int64
	diskOK      bool
	netIn       uint64
	netOut      uint64
	netOK       bool
	sync        []areaTotal
	gpus        []gpuReading
}

// metricRecord is one minute, as sent to Krater. `AgeSeconds` is filled in as it is sent: how long ago the minute
// ended, so that Krater dates it by its own clock and a machine's wrong clock doesn't matter.
type metricRecord struct {
	Seq        int64   `json:"seq"`
	AgeSeconds float64 `json:"age_seconds"`
	Seconds    float64 `json:"seconds"`
	Samples    int     `json:"samples"`

	CPUCores      *float64 `json:"cpu_cores,omitempty"`      // cores busy, mean over the minute
	CPUPeakCores  *float64 `json:"cpu_peak_cores,omitempty"` // the busiest stretch between two samples
	CPULimit      *float64 `json:"cpu_limit,omitempty"`      // cores the container may use
	CPUThrottledS *float64 `json:"cpu_throttled_seconds,omitempty"`

	MemBytes *int64 `json:"mem_bytes,omitempty"`
	MemPeak  *int64 `json:"mem_peak_bytes,omitempty"`
	MemLimit *int64 `json:"mem_limit_bytes,omitempty"`
	OOMKills *int64 `json:"oom_kills,omitempty"`

	DiskUsed  *int64 `json:"disk_used_bytes,omitempty"`
	DiskPeak  *int64 `json:"disk_peak_bytes,omitempty"`
	DiskTotal *int64 `json:"disk_total_bytes,omitempty"`

	NetIn      *uint64  `json:"net_in_bytes,omitempty"` // the totals at the minute's end
	NetOut     *uint64  `json:"net_out_bytes,omitempty"`
	NetInBps   *float64 `json:"net_in_bps,omitempty"` // bytes per second
	NetInPeak  *float64 `json:"net_in_peak_bps,omitempty"`
	NetOutBps  *float64 `json:"net_out_bps,omitempty"`
	NetOutPeak *float64 `json:"net_out_peak_bps,omitempty"`

	// The runner's own restores and saves in the minute, by area (inputs, checkpoints, outputs, workspace, logs): a
	// part of the network figures above. Areas that moved nothing are left out.
	Sync map[string]syncRecord `json:"sync,omitempty"`

	GPUs []gpuRecord `json:"gpus,omitempty"`
	end  time.Time
}

type syncRecord struct {
	InBytes    uint64   `json:"in_bytes"` // in the minute, not a running total
	OutBytes   uint64   `json:"out_bytes"`
	InBps      *float64 `json:"in_bps,omitempty"`
	InPeakBps  *float64 `json:"in_peak_bps,omitempty"`
	OutBps     *float64 `json:"out_bps,omitempty"`
	OutPeakBps *float64 `json:"out_peak_bps,omitempty"`
}

// syncState is one area's count across records: the totals at the last record's end, and the rates for peaks.
type syncState struct {
	in, out             counter
	lastIn, lastOut     uint64
	closedIn, closedOut uint64
}

type gpuRecord struct {
	Vendor      string   `json:"vendor"`
	Index       int      `json:"index"`
	Name        string   `json:"name,omitempty"`
	Util        *float64 `json:"util,omitempty"`
	UtilPeak    *float64 `json:"util_peak,omitempty"`
	MemBytes    *int64   `json:"mem_bytes,omitempty"`
	MemPeak     *int64   `json:"mem_peak_bytes,omitempty"`
	MemTotal    *int64   `json:"mem_total_bytes,omitempty"`
	TempC       *float64 `json:"temp_c,omitempty"`
	TempPeakC   *float64 `json:"temp_peak_c,omitempty"`
	PowerW      *float64 `json:"power_w,omitempty"`
	PowerPeakW  *float64 `json:"power_peak_w,omitempty"`
	PowerLimitW *float64 `json:"power_limit_w,omitempty"`
}

// gauge is a level sampled over a record: its mean and peak.
type gauge struct {
	sum  float64
	n    int
	peak float64
}

func (g *gauge) add(v float64) {
	if g.n == 0 || v > g.peak {
		g.peak = v
	}
	g.sum += v
	g.n++
}

func (g *gauge) addPtr(v *float64) {
	if v != nil {
		g.add(*v)
	}
}

func (g *gauge) addInt(v *int64) {
	if v != nil {
		g.add(float64(*v))
	}
}

// floats returns the mean and peak, nil when nothing was sampled.
func (g *gauge) floats() (*float64, *float64) {
	if g.n == 0 {
		return nil, nil
	}
	mean, peak := g.sum/float64(g.n), g.peak
	return &mean, &peak
}

func (g *gauge) ints() (*int64, *int64) {
	if g.n == 0 {
		return nil, nil
	}
	mean, peak := int64(g.sum/float64(g.n)), int64(g.peak)
	return &mean, &peak
}

// counter turns a running total (CPU seconds, bytes) into a rate: the mean over a record and the highest between two
// samples. It lives across records, so each record's mean starts at the last reading of the one before.
type counter struct {
	baseAt, lastAt time.Time
	base, last     float64
	seen           bool
	peak           float64
	peakOK         bool
}

func (c *counter) add(at time.Time, v float64) {
	switch {
	case !c.seen:
		c.base, c.baseAt = v, at
	case v < c.last:
		// It went down: a new cgroup or network namespace (the container restarted). Count again from here.
		c.base, c.baseAt = v, at
	case at.After(c.lastAt):
		if rate := (v - c.last) / at.Sub(c.lastAt).Seconds(); !c.peakOK || rate > c.peak {
			c.peak, c.peakOK = rate, true
		}
	}
	c.last, c.lastAt, c.seen = v, at, true
}

// close returns the record's mean and peak rate (nil without two readings) and starts the next record from here.
func (c *counter) close() (*float64, *float64, float64) {
	defer func() { c.base, c.baseAt, c.peak, c.peakOK = c.last, c.lastAt, 0, false }()
	wall := c.lastAt.Sub(c.baseAt).Seconds()
	if !c.seen || wall <= 0 {
		return nil, nil, 0
	}
	mean := (c.last - c.base) / wall
	peak := mean
	if c.peakOK {
		peak = max(c.peak, mean)
	}
	return &mean, &peak, wall
}

// accumulator gathers the levels of the record being built.
type accumulator struct {
	start, last time.Time
	n           int
	cpuLimit    float64
	cpuLimitOK  bool
	mem, disk   gauge
	memLimit    int64
	limitOK     bool
	oom         int64
	oomOK       bool
	diskTotal   int64
	netIn       uint64
	netOut      uint64
	netOK       bool
	gpus        map[string]*gpuAcc
}

type gpuAcc struct {
	vendor, name           string
	index                  int
	util, mem, temp, power gauge
	memTotal               int64
	memTotalOK             bool
	powerCap               float64
	powerCapOK             bool
}

// add folds one sample into the record being built.
func (m *Metrics) add(s sample) {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := &m.acc
	if a.n == 0 {
		a.start = s.at
		a.gpus = map[string]*gpuAcc{}
	}
	a.n++
	a.last = s.at
	if s.cpuOK {
		m.cpu.add(s.at, s.cpu.Seconds())
		a.cpuLimit, a.cpuLimitOK = s.cpuLimit, true
	}
	if s.throttledOK {
		m.throttled.add(s.at, s.throttled.Seconds())
	}
	if s.memOK {
		a.mem.add(float64(s.mem))
	}
	if s.limitOK {
		a.memLimit, a.limitOK = s.memLimit, true
	}
	if s.oomOK {
		a.oom, a.oomOK = s.oom, true
	}
	if s.diskOK {
		a.disk.add(float64(s.diskUsed))
		a.diskTotal = s.diskTotal
	}
	if s.netOK {
		m.netIn.add(s.at, float64(s.netIn))
		m.netOut.add(s.at, float64(s.netOut))
		a.netIn, a.netOut, a.netOK = s.netIn, s.netOut, true
	}
	for _, t := range s.sync {
		st := m.syncs[t.Area]
		if st == nil {
			if m.syncs == nil {
				m.syncs = map[string]*syncState{}
			}
			st = &syncState{}
			if !m.lastSampleAt.IsZero() {
				// The area moved its first bytes since the last sample: they count from zero then.
				st.in.add(m.lastSampleAt, 0)
				st.out.add(m.lastSampleAt, 0)
			}
			m.syncs[t.Area] = st
		}
		st.in.add(s.at, float64(t.In))
		st.out.add(s.at, float64(t.Out))
		st.lastIn, st.lastOut = t.In, t.Out
	}
	m.lastSampleAt = s.at
	for _, g := range s.gpus {
		key := g.Vendor + "/" + strconv.Itoa(g.Index)
		acc := a.gpus[key]
		if acc == nil {
			acc = &gpuAcc{vendor: g.Vendor, index: g.Index}
			a.gpus[key] = acc
		}
		if g.Name != "" {
			acc.name = g.Name
		}
		acc.util.addPtr(g.Util)
		acc.mem.addInt(g.MemUsed)
		acc.temp.addPtr(g.TempC)
		acc.power.addPtr(g.PowerW)
		if g.MemTotal != nil {
			acc.memTotal, acc.memTotalOK = *g.MemTotal, true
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
	m.recordFrom = a.last
	m.seq++
	r := metricRecord{Seq: m.seq, Samples: a.n, end: a.last, Seconds: a.last.Sub(a.start).Seconds()}
	var wall float64
	r.CPUCores, r.CPUPeakCores, wall = m.cpu.close()
	r.Seconds = max(r.Seconds, wall)
	if a.cpuLimitOK {
		limit := a.cpuLimit
		r.CPULimit = &limit
	}
	if mean, _, wall := m.throttled.close(); mean != nil {
		seconds := *mean * wall // the throttled time in the minute, not a rate
		r.CPUThrottledS = &seconds
	}
	r.MemBytes, r.MemPeak = a.mem.ints()
	if a.limitOK {
		limit := a.memLimit
		r.MemLimit = &limit
	}
	if a.oomOK {
		oom := a.oom
		r.OOMKills = &oom
	}
	if r.DiskUsed, r.DiskPeak = a.disk.ints(); r.DiskUsed != nil {
		total := a.diskTotal
		r.DiskTotal = &total
	}
	r.NetInBps, r.NetInPeak, _ = m.netIn.close()
	r.NetOutBps, r.NetOutPeak, _ = m.netOut.close()
	if a.netOK {
		in, out := a.netIn, a.netOut
		r.NetIn, r.NetOut = &in, &out
	}
	for area, st := range m.syncs {
		_, inPeak, _ := st.in.close()
		_, outPeak, _ := st.out.close()
		rec := syncRecord{InBytes: st.lastIn - st.closedIn, OutBytes: st.lastOut - st.closedOut}
		st.closedIn, st.closedOut = st.lastIn, st.lastOut
		if rec.InBytes == 0 && rec.OutBytes == 0 {
			continue
		}
		if r.Seconds > 0 {
			rec.InBps, rec.InPeakBps = rates(rec.InBytes, r.Seconds, inPeak)
			rec.OutBps, rec.OutPeakBps = rates(rec.OutBytes, r.Seconds, outPeak)
		}
		if r.Sync == nil {
			r.Sync = map[string]syncRecord{}
		}
		r.Sync[area] = rec
	}
	keys := make([]string, 0, len(a.gpus))
	for key := range a.gpus {
		keys = append(keys, key)
	}
	sort.Slice(keys, func(i, j int) bool {
		gi, gj := a.gpus[keys[i]], a.gpus[keys[j]]
		return gi.vendor < gj.vendor || (gi.vendor == gj.vendor && gi.index < gj.index)
	})
	for _, key := range keys {
		g := a.gpus[key]
		rec := gpuRecord{Vendor: g.vendor, Index: g.index, Name: g.name}
		rec.Util, rec.UtilPeak = g.util.floats()
		rec.MemBytes, rec.MemPeak = g.mem.ints()
		rec.TempC, rec.TempPeakC = g.temp.floats()
		rec.PowerW, rec.PowerPeakW = g.power.floats()
		if g.memTotalOK {
			total := g.memTotal
			rec.MemTotal = &total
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

// rates is a minute's mean rate from its bytes and seconds, and its peak: the busiest stretch between two samples,
// never below the mean.
func rates(bytes uint64, seconds float64, peak *float64) (*float64, *float64) {
	mean := float64(bytes) / seconds
	top := mean
	if peak != nil && *peak > top {
		top = *peak
	}
	return &mean, &top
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
		if m.recordDue(s.at) {
			m.closeRecord()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// recordDue says whether the samples so far make a record. A record runs from where the last one ended (its
// counters start there), not from its own first sample, or each would take one sample more than RecordEvery.
func (m *Metrics) recordDue(at time.Time) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	from := m.recordFrom
	if from.IsZero() {
		from = m.acc.start
	}
	return m.acc.n > 0 && at.Sub(from) >= m.RecordEvery-m.SampleEvery/2
}

// read takes one sample of everything this machine can report.
func (m *Metrics) read(ctx context.Context, cg *cgroupReader) sample {
	var s sample
	cg.read(&s)
	s.at = time.Now() // after the CPU counter: CPU use is counter over time, and the two belong together
	if m.Disk != nil {
		s.diskUsed, s.diskTotal, s.diskOK = m.Disk()
	} else if m.DiskPath != "" {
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
	if m.Sync != nil {
		s.sync = m.Sync()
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
	if usec, ok := keyedValue(filepath.Join(c.Root, "cpu.stat"), "throttled_usec"); ok {
		s.throttled, s.throttledOK = time.Duration(usec)*time.Microsecond, true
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
			if ns, ok := keyedValue(filepath.Join(c.Root, dir, "cpu.stat"), "throttled_time"); ok {
				s.throttled, s.throttledOK = time.Duration(ns), true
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
