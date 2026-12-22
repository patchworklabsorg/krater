package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// A job's processes are in cgroups the agent makes inside its own service's cgroup, which systemd hands to the
// service's user (Delegate=yes). Apptainer's --apply-cgroups isn't used: as a normal user it asks systemd for a scope
// outside the service, which would then outlive it.
//
//	<service>/agent            the agent
//	<service>/job-<id>/runner  the job's runner
//	<service>/job-<id>/keeper  what ends the box if the runner dies
//	<service>/job-<id>/box     the job's limits, for everything in the sandbox
//	<service>/job-<id>/box/start-*  one start of the sandbox: see forStart

const cgroupMount = "/sys/fs/cgroup"

// Limits of one job.
type Limits struct {
	MemoryBytes int64   `json:"memory_bytes"`
	CPUs        float64 `json:"cpus"`
	Processes   int64   `json:"processes"`
	DiskBytes   int64   `json:"disk_bytes"`
	// What the project's shared folder may hold, for all its jobs on this machine together.
	SharedBytes int64 `json:"shared_bytes"`
	// Free space and files that must stay on the job folder's disk, whoever uses them up.
	DiskReserve int64 `json:"disk_reserve_bytes"`
}

const minFreeFiles = 50_000

type cgroup string

// ownCgroup is the cgroup this process is in.
func ownCgroup() (cgroup, error) {
	data, err := os.ReadFile("/proc/self/cgroup")
	if err != nil {
		return "", err
	}
	path, ok := strings.CutPrefix(strings.TrimSpace(string(data)), "0::/")
	if !ok || strings.Contains(path, "\n") {
		return "", errors.New("this machine doesn't use cgroup v2 alone")
	}
	return cgroup(filepath.Join(cgroupMount, path)), nil
}

func (c cgroup) write(file, value string) error {
	return os.WriteFile(filepath.Join(string(c), file), []byte(value), 0)
}

func (c cgroup) read(file string) string {
	data, _ := os.ReadFile(filepath.Join(string(c), file))
	return strings.TrimSpace(string(data))
}

// delegatedCgroup prepares the service's cgroup for jobs: this process moves to a leaf of its own, because a cgroup
// with limits for its children can't hold processes itself. It fails where the cgroup isn't this user's.
func delegatedCgroup() (cgroup, error) {
	root, err := ownCgroup()
	if err != nil {
		return "", err
	}
	if filepath.Base(string(root)) == "agent" {
		return cgroup(filepath.Dir(string(root))), nil
	}
	leaf := root.child("agent")
	_ = os.Remove(string(leaf)) // of a service that was killed: see forStart
	if err := os.Mkdir(string(leaf), 0o755); err != nil && !errors.Is(err, os.ErrExist) {
		return "", fmt.Errorf("the service's cgroup isn't delegated to this user (Delegate=yes): %w", err)
	}
	if err := leaf.write("cgroup.procs", "0"); err != nil {
		return "", fmt.Errorf("can't move to a cgroup of my own: %w", err)
	}
	return root, root.enable()
}

func (c cgroup) child(name string) cgroup { return cgroup(filepath.Join(string(c), name)) }

func (c cgroup) enable() error {
	if err := c.write("cgroup.subtree_control", "+cpu +memory +pids"); err != nil {
		return fmt.Errorf("can't limit CPU, memory and processes here: %w", err)
	}
	return nil
}

// newJobCgroup makes a job's cgroups with its limits, and reads the limits back.
func newJobCgroup(service cgroup, name string, l Limits) (cgroup, error) {
	if err := l.check(); err != nil {
		return "", err
	}
	job := service.child(name)
	for _, c := range []cgroup{job, job.child("runner"), job.child("keeper"), job.child("box")} {
		if err := os.Mkdir(string(c), 0o755); err != nil {
			return "", err
		}
		if c == job {
			if err := job.enable(); err != nil {
				return "", err
			}
		}
	}
	set := func(leaf string, files map[string]string) error {
		for file, value := range files {
			c := job.child(leaf)
			if file == "memory.swap.max" && c.read(file) == "" {
				continue // a kernel without swap accounting: checkLimits looks if there is swap
			}
			if err := c.write(file, value); err != nil {
				return err
			}
		}
		return nil
	}
	small := func(memory, pids int64) map[string]string {
		return map[string]string{"memory.max": strconv.FormatInt(memory, 10), "memory.swap.max": "0", "pids.max": strconv.FormatInt(pids, 10)}
	}
	if err := errors.Join(set("runner", small(2<<30, 512)), set("keeper", small(64<<20, 32)), set("box", l.files())); err != nil {
		return "", err
	}
	return job, job.checkLimits(l)
}

func (l Limits) check() error {
	if l.MemoryBytes < 1<<20 || l.Processes < 16 || l.CPUs < 0.1 || l.DiskBytes < 1<<20 || l.DiskReserve < 1 {
		return fmt.Errorf("limits missing or too small: %+v", l)
	}
	return nil
}

func (l Limits) files() map[string]string {
	const period = 100_000
	page := int64(os.Getpagesize()) // the kernel rounds down to whole pages
	return map[string]string{
		"memory.max": strconv.FormatInt(l.MemoryBytes/page*page, 10), "memory.swap.max": "0",
		"pids.max": strconv.FormatInt(l.Processes, 10), "cpu.max": fmt.Sprintf("%d %d", int64(l.CPUs*period), period),
	}
}

// checkLimits reads what the kernel has. The agent made the cgroup, and the runner doesn't take its word for it.
func (c cgroup) checkLimits(l Limits) error {
	if err := l.check(); err != nil {
		return err
	}
	for file, want := range l.files() {
		got := c.child("box").read(file)
		if file == "memory.swap.max" && got == "" {
			swaps, err := os.ReadFile("/proc/swaps")
			if err == nil && strings.Count(strings.TrimSpace(string(swaps)), "\n") == 0 {
				continue
			}
		}
		if got != want {
			return fmt.Errorf("%s of the job is %q, not %q", file, got, want)
		}
	}
	return nil
}

// forStart makes a new cgroup in this one for one start of the sandbox. The limits are this one's and hold for all in it,
// and to end this one ends all in it. Linux 6.14 to 7.2 kills a process at its birth when it starts in a cgroup that was
// ended once, although nothing ends it now ("cgroup: fix spurious SIGKILL of CLONE_INTO_CGROUP children").
func (c cgroup) forStart() (cgroup, error) {
	for _, old := range c.starts() {
		_ = os.Remove(old) // fails while something is in it
	}
	dir, err := os.MkdirTemp(string(c), "start-")
	if err != nil {
		return "", fmt.Errorf("can't make a cgroup for this start: %w", err)
	}
	return cgroup(dir), nil
}

func (c cgroup) starts() []string {
	dirs, _ := filepath.Glob(filepath.Join(string(c), "start-*"))
	return dirs
}

// into makes a command's process start inside the cgroup, before it runs one instruction.
func (c cgroup) into(attr *syscall.SysProcAttr) (*os.File, error) {
	dir, err := os.OpenFile(string(c), os.O_RDONLY|syscall.O_DIRECTORY, 0)
	if err != nil {
		return nil, err
	}
	attr.UseCgroupFD, attr.CgroupFD = true, int(dir.Fd())
	return dir, nil
}

// pids are the processes in the cgroup and in its starts. It fails when the cgroup can't be read: "nothing runs" must be known, not assumed.
func (c cgroup) pids() ([]int, error) {
	data, err := os.ReadFile(filepath.Join(string(c), "cgroup.procs"))
	for _, dir := range c.starts() {
		in, startErr := os.ReadFile(filepath.Join(dir, "cgroup.procs"))
		if errors.Is(startErr, os.ErrNotExist) || errors.Is(startErr, syscall.ENODEV) {
			continue // it was removed meanwhile, so it was empty
		}
		data, err = append(data, in...), errors.Join(err, startErr)
	}
	if err != nil {
		return nil, fmt.Errorf("the job's processes can't be listed: %w", err)
	}
	var out []int
	for _, line := range strings.Fields(string(data)) {
		pid, err := strconv.Atoi(line)
		if err != nil {
			return nil, fmt.Errorf("the job's processes can't be listed: %w", err)
		}
		out = append(out, pid)
	}
	return out, nil
}

// kill ends every process in the cgroup and its children at once (no process can escape it by forking), and waits
// until none is left. A process stuck in the kernel, on a dead network share for example, can outlast `wait`.
func (c cgroup) kill(wait time.Duration) error {
	if _, err := os.Stat(string(c)); errors.Is(err, os.ErrNotExist) {
		return nil // a cgroup with a process in it can't be removed
	}
	if err := c.write("cgroup.kill", "1"); err != nil {
		return fmt.Errorf("can't end the job's processes: %w", err)
	}
	for end := time.Now().Add(wait); ; time.Sleep(20 * time.Millisecond) {
		if strings.Contains(c.read("cgroup.events"), "populated 0") {
			return nil
		}
		if time.Now().After(end) {
			return errors.New("some of the job's processes don't end: they are stuck in the kernel")
		}
	}
}

func (c cgroup) remove() {
	for _, dir := range c.child("box").starts() {
		_ = os.Remove(dir)
	}
	for _, leaf := range []string{"runner", "keeper", "box"} {
		_ = os.Remove(string(c.child(leaf)))
	}
	_ = os.Remove(string(c))
}
