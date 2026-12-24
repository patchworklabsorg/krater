package main

import (
	"context"
	"slices"
	"strings"
	"sync"
	"time"
)

// What the machine itself does, for the partner and Krater's staff (docs/compute/partner.md). The agent looks at it on
// the host, not from inside a job, and only while the machine is free for jobs: the partner's own use is not ours to
// report. No name of anything goes to Krater: no network card, address, host, process or user.
//
// The looks are in a goroutine of their own, never in a poll: a poll can be every 5 s, and nvidia-smi hangs when the
// driver is stuck.

const (
	useEvery = 15 * time.Second
	useKept  = 4               // looks in a figure: a minute
	useStale = 3 * time.Minute // an older figure says nothing about now
)

// hostCounters is one look at the machine's own counters and levels.
type hostCounters struct {
	cpuIdle, cpuTotal uint64 // ticks; idle has iowait
	cores             int
	cpuOK             bool
	memUsed, memTotal int64
	memOK             bool
	diskUsed          int64 // of the file system of the agent's folder
	diskTotal         int64
	diskOK            bool
	// The network cards, by name. The names are only to match one look with the next, and stay here.
	cards    map[string]cardBytes
	netSpeed int64 // of the fastest card that is up, in bytes per second; 0: unknown
}

type cardBytes struct{ in, out uint64 }

// useLook is one look, with what happened since the one before.
type useLook struct {
	hostCounters
	at            time.Time
	seconds       float64
	busy, ticks   uint64 // of the CPUs; ticks 0: not known
	netIn, netOut uint64
	netOK         bool
	gpus          map[string]gpuReading // by UUID
}

// useReport is `use` of a poll. All rates are bytes per second. A figure that can't be read is left out.
type useReport struct {
	AgeSeconds float64  `json:"age_seconds"`
	Seconds    float64  `json:"seconds"`
	CPUPercent *float64 `json:"cpu_percent,omitempty"`
	CPUPeak    *float64 `json:"cpu_peak_percent,omitempty"`
	CPUCores   *int     `json:"cpu_cores,omitempty"`
	MemBytes   *int64   `json:"mem_bytes,omitempty"`
	MemTotal   *int64   `json:"mem_total_bytes,omitempty"`
	DiskUsed   *int64   `json:"disk_used_bytes,omitempty"`
	DiskTotal  *int64   `json:"disk_total_bytes,omitempty"`
	NetInBps   *float64 `json:"net_in_bps,omitempty"`
	NetOutBps  *float64 `json:"net_out_bps,omitempty"`
	NetSpeed   *int64   `json:"net_speed_bps,omitempty"`
	GPUs       []useGPU `json:"gpus,omitempty"`
}

type useGPU struct {
	Index       int      `json:"index"` // its place in the machine's list, which is how Krater names a GPU
	Util        *float64 `json:"util,omitempty"`
	MemBytes    *int64   `json:"mem_bytes,omitempty"`
	MemTotal    *int64   `json:"mem_total_bytes,omitempty"`
	TempC       *float64 `json:"temp_c,omitempty"`
	PowerW      *float64 `json:"power_w,omitempty"`
	PowerLimitW *float64 `json:"power_limit_w,omitempty"`
}

type useSampler struct {
	counters func() hostCounters
	gpus     func() map[string]gpuReading // may hang
	every    time.Duration                // between two looks
	patience time.Duration                // how long a look waits for the GPU tool

	mu     sync.Mutex
	paused bool
	gen    int // counts the pauses: a look that began before one is thrown away
	asking bool
	last   *hostCounters
	lastAt time.Time
	looks  []useLook
}

// newUseSampler is paused: nothing is looked at before the agent knows that the partner doesn't use the machine.
func newUseSampler(counters func() hostCounters, gpus func() map[string]gpuReading) *useSampler {
	return &useSampler{counters: counters, gpus: gpus, paused: true, every: useEvery, patience: gpuToolTimeout}
}

// pause drops all that was gathered, also the counters that the next rates would start from: else the first one after the
// pause would be of the partner's own use.
func (u *useSampler) pause(on bool) {
	u.mu.Lock()
	defer u.mu.Unlock()
	u.paused = on
	if on {
		u.gen++
		u.last, u.looks = nil, nil
	}
}

func (u *useSampler) run(ctx context.Context) {
	ticker := time.NewTicker(u.every)
	defer ticker.Stop()
	for {
		u.look(time.Now())
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (u *useSampler) look(now time.Time) {
	u.mu.Lock()
	gen, paused := u.gen, u.paused
	u.mu.Unlock()
	if paused {
		return
	}
	c := u.counters()
	gpus := u.askGPUs()
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.paused || u.gen != gen {
		return
	}
	was, wasAt := u.last, u.lastAt
	u.last, u.lastAt = &c, now
	if was == nil || !now.After(wasAt) {
		return
	}
	look := useLook{hostCounters: c, at: now, seconds: now.Sub(wasAt).Seconds(), gpus: gpus}
	if c.cpuOK && was.cpuOK && c.cpuTotal > was.cpuTotal {
		look.ticks = c.cpuTotal - was.cpuTotal
		// The kernel's iowait can go down.
		idle := min(max(int64(c.cpuIdle-was.cpuIdle), 0), int64(look.ticks))
		look.busy = look.ticks - uint64(idle)
	}
	// Card by card: one that appears or goes, with all that it ever counted, is no traffic.
	for name, is := range c.cards {
		if before, ok := was.cards[name]; ok && is.in >= before.in && is.out >= before.out {
			look.netIn, look.netOut, look.netOK = look.netIn+is.in-before.in, look.netOut+is.out-before.out, true
		}
	}
	u.looks = append(u.looks, look)
	u.looks = slices.Delete(u.looks, 0, max(len(u.looks)-useKept, 0))
}

// askGPUs waits a while for the GPU tool. One that hangs in the kernel can't be given up, so it has a goroutine of its
// own, one at a time, and the other figures go on without it.
func (u *useSampler) askGPUs() map[string]gpuReading {
	u.mu.Lock()
	if u.asking {
		u.mu.Unlock()
		return nil
	}
	u.asking = true
	u.mu.Unlock()
	answer := make(chan map[string]gpuReading, 1)
	go func() {
		gpus := u.gpus()
		u.mu.Lock()
		u.asking = false
		u.mu.Unlock()
		answer <- gpus
	}()
	select {
	case gpus := <-answer:
		return gpus
	case <-time.After(u.patience):
		return nil // an answer that comes later is of no look
	}
}

// report is the newest figure for a machine with these GPUs, or nil when there is none that says something about now.
func (u *useSampler) report(now time.Time, gpus []GPU) *useReport {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.paused || len(u.looks) == 0 {
		return nil
	}
	newest := u.looks[len(u.looks)-1]
	age := now.Sub(newest.at)
	if age > useStale {
		return nil
	}
	r := &useReport{AgeSeconds: max(age.Seconds(), 0)}
	var busy, ticks, netIn, netOut uint64
	var netSeconds, peak float64
	var mem, disk gauge
	for _, l := range u.looks {
		r.Seconds += l.seconds
		if l.ticks > 0 {
			busy, ticks = busy+l.busy, ticks+l.ticks
			peak = max(peak, 100*float64(l.busy)/float64(l.ticks))
		}
		if l.netOK {
			netIn, netOut, netSeconds = netIn+l.netIn, netOut+l.netOut, netSeconds+l.seconds
		}
		if l.memOK {
			mem.add(float64(l.memUsed))
		}
		if l.diskOK {
			disk.add(float64(l.diskUsed))
		}
	}
	if ticks > 0 {
		percent := 100 * float64(busy) / float64(ticks)
		r.CPUPercent, r.CPUPeak = &percent, &peak
	}
	if newest.cores > 0 {
		r.CPUCores = &newest.cores
	}
	if r.MemBytes, _ = mem.ints(); newest.memOK {
		r.MemTotal = &newest.memTotal
	}
	if r.DiskUsed, _ = disk.ints(); newest.diskOK {
		r.DiskTotal = &newest.diskTotal
	}
	if netSeconds > 0 {
		in, out := float64(netIn)/netSeconds, float64(netOut)/netSeconds
		r.NetInBps, r.NetOutBps = &in, &out
	}
	if newest.netSpeed > 0 {
		r.NetSpeed = &newest.netSpeed
	}
	for index, g := range gpus {
		if said, ok := u.gpuFigures(g.UUID); ok {
			said.Index = index
			r.GPUs = append(r.GPUs, said)
		}
	}
	return r
}

// gpuFigures are one GPU's means over the looks. u.mu is held.
func (u *useSampler) gpuFigures(uuid string) (useGPU, bool) {
	var out useGPU
	var util, mem, temp, power gauge
	found := false
	for _, l := range u.looks {
		g, ok := l.gpus[uuid]
		if !ok {
			continue
		}
		found = true
		util.addPtr(g.Util)
		mem.addInt(g.MemUsed)
		temp.addPtr(g.TempC)
		power.addPtr(g.PowerW)
		if g.MemTotal != nil {
			out.MemTotal = g.MemTotal
		}
		if g.PowerCap != nil {
			out.PowerLimitW = g.PowerCap
		}
	}
	out.Util, _ = util.floats()
	out.MemBytes, _ = mem.ints()
	out.TempC, _ = temp.floats()
	out.PowerW, _ = power.floats()
	return out, found
}

// useQuery is the runner's query (gpus.go) with the UUID first, by which the agent knows a GPU.
const useQuery = "uuid," + nvidiaQuery

func parseNvidiaByUUID(out string) map[string]gpuReading {
	gpus := map[string]gpuReading{}
	for _, line := range strings.Split(out, "\n") {
		uuid, rest, _ := strings.Cut(line, ",")
		if parsed := parseNvidia(rest); len(parsed) == 1 {
			gpus[strings.TrimSpace(uuid)] = parsed[0]
		}
	}
	return gpus
}
