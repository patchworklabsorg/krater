package main

import (
	"context"
	"encoding/csv"
	"errors"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// gpuReading is one GPU in one sample; a nil field is one the GPU's tool or driver didn't give.
type gpuReading struct {
	Vendor   string // nvidia, amd, intel
	Index    int    // within its vendor, as that vendor's tools number them
	Name     string
	Util     *float64
	MemUsed  *int64 // bytes
	MemTotal *int64 // bytes
	TempC    *float64
	PowerW   *float64
	PowerCap *float64
}

// GPUs reads every GPU this container has, whatever its maker, and none on a CPU-only machine:
//
//   - NVIDIA through one nvidia-smi query, which sees only the container's own GPUs;
//   - AMD through the amdgpu driver's files in sysfs, so no ROCm tool needs to be in the image. sysfs lists every GPU
//     on the host, other renters' too, so a card counts only when its render node is in the container's /dev/dri;
//   - Intel through xpu-smi (Intel's tool for its data-center GPUs, the ones clouds rent), which also sees only the
//     container's own GPUs. Without xpu-smi an Intel GPU gives no figures, and the runner says so once.
//
// Each tool call is bounded: nvidia-smi and xpu-smi hang when a driver is wedged.
type GPUs struct {
	DRM       string // /sys/class/drm
	Dev       string // /dev/dri
	NvidiaSMI func(ctx context.Context) ([]byte, error)
	XPUSMI    func(ctx context.Context) ([]byte, error)

	mu          sync.Mutex
	noNvidia    bool // nvidia-smi isn't there: don't try it every 15 s
	noXPU       bool
	warnedIntel bool
}

// gpuToolTimeout bounds one call of a GPU tool.
const gpuToolTimeout = 10 * time.Second

// NewGPUs returns the runner's GPU reader with the real tools and paths.
func NewGPUs() *GPUs {
	return &GPUs{
		DRM: "/sys/class/drm", Dev: "/dev/dri",
		NvidiaSMI: func(ctx context.Context) ([]byte, error) {
			return exec.CommandContext(ctx, "nvidia-smi", "--query-gpu="+nvidiaQuery, "--format=csv,noheader,nounits").Output()
		},
		XPUSMI: func(ctx context.Context) ([]byte, error) {
			// 0 utilization, 1 power, 3 core temperature, 18 memory used (MiB), for all devices, once.
			return exec.CommandContext(ctx, "xpu-smi", "dump", "-d", "-1", "-m", "0,1,3,18", "-n", "1").Output()
		},
	}
}

// Read returns every GPU's figures now.
func (g *GPUs) Read(ctx context.Context) []gpuReading {
	gpus := g.nvidia(ctx)
	gpus = append(gpus, g.amd()...)
	return append(gpus, g.intel(ctx)...)
}

// MeanUtil is the mean use of the container's AMD and Intel GPUs, for the heartbeat on a machine where nvidia-smi
// gives nothing (nvidiaSMI is still what an NVIDIA machine's heartbeat reports, exactly as before).
func (g *GPUs) MeanUtil(ctx context.Context) (float64, bool) {
	var sum float64
	n := 0
	for _, gpu := range append(g.amd(), g.intel(ctx)...) {
		if gpu.Util != nil {
			sum += *gpu.Util
			n++
		}
	}
	if n == 0 {
		return 0, false
	}
	return sum / float64(n), true
}

func (g *GPUs) tool(ctx context.Context, run func(context.Context) ([]byte, error), missing *bool) ([]byte, bool) {
	g.mu.Lock()
	skip := run == nil || *missing
	g.mu.Unlock()
	if skip {
		return nil, false
	}
	ctx, cancel := context.WithTimeout(ctx, gpuToolTimeout)
	defer cancel()
	out, err := run(ctx)
	if err != nil {
		if isNotFound(err) {
			g.mu.Lock()
			*missing = true
			g.mu.Unlock()
		}
		return nil, false
	}
	return out, true
}

// isNotFound says the tool isn't installed (as opposed to failing this once).
func isNotFound(err error) bool {
	var execErr *exec.Error
	return errors.As(err, &execErr)
}

// --- NVIDIA ---

// The name goes last: it is the one field that could hold a comma.
const nvidiaQuery = "index,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit,name"

func (g *GPUs) nvidia(ctx context.Context) []gpuReading {
	out, ok := g.tool(ctx, g.NvidiaSMI, &g.noNvidia)
	if !ok {
		return nil
	}
	return parseNvidia(string(out))
}

func parseNvidia(s string) []gpuReading {
	var gpus []gpuReading
	for _, line := range strings.Split(strings.TrimSpace(s), "\n") {
		fields := strings.Split(line, ",")
		if len(fields) < 7 {
			continue
		}
		index, err := strconv.Atoi(strings.TrimSpace(fields[0]))
		if err != nil {
			continue
		}
		gpu := gpuReading{
			Vendor: "nvidia", Index: index, Util: number(fields[1]), MemUsed: mib(fields[2]), MemTotal: mib(fields[3]),
			TempC: number(fields[4]), PowerW: number(fields[5]), PowerCap: number(fields[6]),
		}
		if len(fields) > 7 {
			gpu.Name = strings.TrimSpace(strings.Join(fields[7:], ","))
		}
		gpus = append(gpus, gpu)
	}
	return gpus
}

// --- AMD ---

func (g *GPUs) amd() []gpuReading {
	if g.DRM == "" {
		return nil
	}
	cards, _ := filepath.Glob(filepath.Join(g.DRM, "card*"))
	sort.Slice(cards, func(i, j int) bool { return cardNumber(cards[i]) < cardNumber(cards[j]) })
	var gpus []gpuReading
	for _, card := range cards {
		if strings.Contains(filepath.Base(card), "-") || cardNumber(card) < 0 {
			continue // a connector (card0-DP-1), not a GPU
		}
		device := filepath.Join(card, "device")
		if driver, err := os.Readlink(filepath.Join(device, "driver")); err != nil || filepath.Base(driver) != "amdgpu" {
			continue
		}
		if !g.ours(device) {
			continue
		}
		gpu := gpuReading{Vendor: "amd", Index: len(gpus), Name: readTrim(filepath.Join(device, "product_name"))}
		if v, ok := intFile(filepath.Join(device, "gpu_busy_percent")); ok {
			util := float64(v)
			gpu.Util = &util
		}
		if v, ok := intFile(filepath.Join(device, "mem_info_vram_used")); ok {
			gpu.MemUsed = &v
		}
		if v, ok := intFile(filepath.Join(device, "mem_info_vram_total")); ok {
			gpu.MemTotal = &v
		}
		if hwmons, _ := filepath.Glob(filepath.Join(device, "hwmon", "hwmon*")); len(hwmons) > 0 {
			hw := hwmons[0]
			gpu.TempC = scaled(hw, []string{"temp1_input"}, 1000)
			gpu.PowerW = scaled(hw, []string{"power1_average", "power1_input"}, 1_000_000)
			gpu.PowerCap = scaled(hw, []string{"power1_cap"}, 1_000_000)
		}
		gpus = append(gpus, gpu)
	}
	return gpus
}

// ours says whether the container has the card: one of its render nodes is in the container's /dev/dri.
func (g *GPUs) ours(device string) bool {
	nodes, _ := filepath.Glob(filepath.Join(device, "drm", "renderD*"))
	for _, node := range nodes {
		if fileExists(filepath.Join(g.Dev, filepath.Base(node))) {
			return true
		}
	}
	return false
}

func cardNumber(path string) int {
	n, err := strconv.Atoi(strings.TrimPrefix(filepath.Base(path), "card"))
	if err != nil {
		return -1
	}
	return n
}

// scaled reads the first of `names` in dir that holds an integer, divided by `unit` (sysfs gives milli-degrees and
// microwatts).
func scaled(dir string, names []string, unit float64) *float64 {
	for _, name := range names {
		if v, ok := intFile(filepath.Join(dir, name)); ok {
			f := float64(v) / unit
			return &f
		}
	}
	return nil
}

// --- Intel ---

func (g *GPUs) intel(ctx context.Context) []gpuReading {
	out, ok := g.tool(ctx, g.XPUSMI, &g.noXPU)
	if ok {
		return parseXPUDump(string(out))
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.noXPU && !g.warnedIntel && g.hasIntelGPU() {
		g.warnedIntel = true
		logf("this machine has an Intel GPU but no xpu-smi, so its GPU figures can't be read")
	}
	return nil
}

func (g *GPUs) hasIntelGPU() bool {
	cards, _ := filepath.Glob(filepath.Join(g.DRM, "card*"))
	for _, card := range cards {
		device := filepath.Join(card, "device")
		driver, err := os.Readlink(filepath.Join(device, "driver"))
		if err == nil && (filepath.Base(driver) == "i915" || filepath.Base(driver) == "xe") && g.ours(device) {
			return true
		}
	}
	return false
}

// parseXPUDump reads `xpu-smi dump` CSV by its header names, so a version that orders the columns differently still
// reads right: "Timestamp, DeviceId, GPU Utilization (%), GPU Power (W), GPU Core Temperature (Celsius Degree),
// GPU Memory Used (MiB)".
func parseXPUDump(s string) []gpuReading {
	r := csv.NewReader(strings.NewReader(s))
	r.FieldsPerRecord = -1
	r.TrimLeadingSpace = true
	rows, err := r.ReadAll()
	if err != nil || len(rows) < 2 {
		return nil
	}
	col := map[string]int{}
	for i, name := range rows[0] {
		name = strings.ToLower(strings.TrimSpace(name))
		switch {
		case name == "deviceid":
			col["id"] = i
		case strings.HasPrefix(name, "gpu utilization"):
			col["util"] = i
		case strings.HasPrefix(name, "gpu power"):
			col["power"] = i
		case strings.HasPrefix(name, "gpu core temperature"):
			col["temp"] = i
		case strings.HasPrefix(name, "gpu memory used"):
			col["mem"] = i
		}
	}
	idCol, ok := col["id"]
	if !ok {
		return nil
	}
	field := func(row []string, key string) string {
		if i, ok := col[key]; ok && i < len(row) {
			return row[i]
		}
		return ""
	}
	var gpus []gpuReading
	for _, row := range rows[1:] {
		if idCol >= len(row) {
			continue
		}
		id, err := strconv.Atoi(strings.TrimSpace(row[idCol]))
		if err != nil {
			continue // a repeated header, or a line of text
		}
		gpus = append(gpus, gpuReading{
			Vendor: "intel", Index: id, Util: number(field(row, "util")), PowerW: number(field(row, "power")),
			TempC: number(field(row, "temp")), MemUsed: mib(field(row, "mem")),
		})
	}
	return gpus
}

// --- fields ---

// number parses one tool field; "[N/A]", "N/A", "[Not Supported]" and the like are nil.
func number(field string) *float64 {
	v, err := strconv.ParseFloat(strings.TrimSpace(field), 64)
	if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
		return nil
	}
	return &v
}

// mib parses a field in MiB, as bytes.
func mib(field string) *int64 {
	if v := number(field); v != nil {
		b := int64(*v * 1024 * 1024)
		return &b
	}
	return nil
}
