package main

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// The agent's service can read all of these (setup-machine.sh): it has the machine's /proc and /sys.
func (h *linuxHost) Counters(state string) hostCounters {
	return readCounters("/proc", "/sys/class/net", state)
}

func (h *linuxHost) GPUUse() map[string]gpuReading {
	ctx, cancel := context.WithTimeout(context.Background(), gpuToolTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, nvidiaSMIPath, "--query-gpu="+useQuery, "--format=csv,noheader,nounits")
	cmd.Env, cmd.WaitDelay = []string{}, time.Second
	out, _ := cmd.Output() // what it printed also counts when it failed for one GPU
	return parseNvidiaByUUID(string(out))
}

// readCounters reads /proc, /sys/class/net and the file system of a folder.
func readCounters(proc, network, folder string) hostCounters {
	var c hostCounters
	c.readCPU(filepath.Join(proc, "stat"))
	meminfo := filepath.Join(proc, "meminfo")
	total, ok1 := keyedValue(meminfo, "MemTotal:")
	free, ok2 := keyedValue(meminfo, "MemAvailable:")
	if ok1 && ok2 && total > 0 {
		c.memTotal, c.memUsed, c.memOK = total*1024, max(total-free, 0)*1024, true
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(folder, &st); err == nil && st.Blocks > 0 {
		size := int64(st.Bsize)
		c.diskTotal = int64(st.Blocks) * size
		c.diskUsed, c.diskOK = c.diskTotal-int64(st.Bfree)*size, true
	}
	c.readCards(network)
	return c
}

func (c *hostCounters) readCPU(path string) {
	data, err := os.ReadFile(path)
	if err != nil {
		return
	}
	for _, line := range strings.Split(string(data), "\n") {
		f := strings.Fields(line)
		switch {
		case len(f) == 0 || !strings.HasPrefix(f[0], "cpu"):
		case f[0] != "cpu":
			c.cores++
		case len(f) > 4:
			// user nice system idle iowait irq softirq steal; the guests' time after them is in user and nice already.
			for i, word := range f[1:min(len(f), 9)] {
				ticks, err := strconv.ParseUint(word, 10, 64)
				if err != nil {
					return
				}
				c.cpuTotal += ticks
				if i == 3 || i == 4 {
					c.cpuIdle += ticks
				}
			}
			c.cpuOK = true
		}
	}
}

// readCards takes the physical network cards, those with a device: not the loopback, a bridge, veth or tunnel, whose
// packets a card has counted or which never leave the machine.
func (c *hostCounters) readCards(network string) {
	links, _ := os.ReadDir(network)
	for _, l := range links {
		dir := filepath.Join(network, l.Name())
		if !fileExists(filepath.Join(dir, "device")) {
			continue
		}
		in, ok1 := intFile(filepath.Join(dir, "statistics", "rx_bytes"))
		out, ok2 := intFile(filepath.Join(dir, "statistics", "tx_bytes"))
		if ok1 && ok2 {
			if c.cards == nil {
				c.cards = map[string]cardBytes{}
			}
			c.cards[l.Name()] = cardBytes{uint64(in), uint64(out)}
		}
		// In Mbit/s; -1 or an error where the card doesn't say.
		if mbit, ok := intFile(filepath.Join(dir, "speed")); ok && mbit > 0 && readTrim(filepath.Join(dir, "operstate")) == "up" {
			c.netSpeed = max(c.netSpeed, mbit*125_000)
		}
	}
}
