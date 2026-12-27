package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

// The guard is the first program in the sandbox: this binary, bound read-only from the host. It looks at the sandbox
// it is in, the one the job's command will run in, and becomes the command only if every protection is there. So no
// wrong flag, no setting of the machine's Apptainer and no new version of it can start a job half protected. Nothing of
// the image's runs before it: the host makes sure of that from outside (waitForGuard), and gives the order only then.

const (
	guardFolder = "/.krater"
	guardPath   = guardFolder + "/guard"
	jobFolder   = "/krater"
	sharedPath  = "/krater-shared"
	modelsPath  = guardFolder + "/models"
	boxHostname = boxName
	imageMeta   = "/.singularity.d"          // the image's own scripts: hidden
	imageEnv    = guardFolder + "/image-env" // but its environment, for the command
	driverLibs  = guardFolder + "/libs"
)

// guardOrder comes on the guard's standard input, which it closes before the command runs. The command and its
// environment, secrets too, are never in an argument, where every user of the machine could read them.
type guardOrder struct {
	Nonce          string            `json:"nonce"`
	Command        string            `json:"command"` // blank: only check
	Env            []string          `json:"env"`
	HostNamespaces map[string]string `json:"host_namespaces"`
	Listeners      []string          `json:"listeners"` // open on the host: none may answer
	Devices        []string          `json:"devices"`   // the job's GPU nodes, all of them and no others
	Shared         bool              `json:"shared"`
	Models         bool              `json:"models,omitempty"`
	Cluster        string            `json:"cluster,omitempty"` // the machine's address in a cluster job; blank: none
	Shell          bool              `json:"shell,omitempty"`   // the job has terminals of its own, and standard input stays open
	Escape         *escapeTargets    `json:"escape,omitempty"`  // try to get out, and run no command
}

var namespaceKinds = []string{"user", "pid", "ipc", "net", "mnt", "uts", "cgroup"}

func namespaces(process string) map[string]string {
	out := map[string]string{}
	for _, kind := range namespaceKinds {
		out[kind], _ = os.Readlink("/proc/" + process + "/ns/" + kind)
	}
	return out
}

// command is all of the order that is still there when the image's own programs run: they can read it.
func (o guardOrder) command() jobCommand {
	return jobCommand{Command: o.Command, Env: o.Env, Driver: len(o.Devices) > 0}
}

func guardVerdict(nonce, verdict string) string {
	return "krater-guard " + nonce + " " + verdict + "\n"
}

func guardMain() int {
	runtime.LockOSThread()
	extra := openFiles() // before this program opens files of its own
	fake := checkProc()
	var order guardOrder
	if err := json.NewDecoder(io.LimitReader(os.Stdin, 8<<20)).Decode(&order); err != nil || order.Nonce == "" {
		fmt.Println("krater-guard: no order")
		return ExitUnsafe
	}
	wrong := fake
	if len(extra) > 0 {
		wrong = append(wrong, "files of the host are open: "+strings.Join(extra, ", "))
	}
	for _, check := range []func(guardOrder) []string{
		checkRights, checkCalls, checkNamespaces, checkCgroup, checkMounts, checkTerminals, checkDevices, checkNetwork,
	} {
		wrong = append(wrong, check(order)...)
	}
	if len(wrong) > 0 {
		fmt.Print(guardVerdict(order.Nonce, "refused: "+strings.ReplaceAll(strings.Join(wrong, "; "), "\n", " ")))
		return ExitUnsafe
	}
	fmt.Print(guardVerdict(order.Nonce, "ok"))
	if order.Escape != nil {
		return escapeTest(order)
	}
	if order.Command == "" {
		return 0
	}
	var err error
	if order.Shell {
		if err = startShellHelper(); err != nil { // the job runs without one: Krater never hears that a shell is ready
			fmt.Println("krater: this job has no shell:", err)
		}
	}
	err = emptyInput()
	if err == nil {
		err = os.Chdir(jobFolder)
	}
	if err == nil {
		err = leaveCommand(order.command())
	}
	if err == nil {
		err = syscall.Exec("/bin/sh", []string{"sh", "-c", imageScript}, jobEnvironment(os.Environ(), nil))
	}
	fmt.Println("krater: can't run the command:", err)
	return 127
}

// imageScript: the image's environment is made by its own scripts. They come first and in a shell of their own; then this
// program puts the job's variables over theirs.
const imageScript = `for f in ` + imageEnv + `/*.sh; do [ -f "$f" ] && . "$f"; done; exec ` + guardPath + ` command`

// emptyInput puts /dev/null in the place of the order. It closes the file that it opened, and at once: Go would do that
// when it likes, by a number that can be the command's by then (leaveCommand).
func emptyInput() error {
	null, err := os.Open("/dev/null")
	if err != nil {
		return err
	}
	defer null.Close()
	return syscall.Dup3(int(null.Fd()), 0, 0)
}

// leaveCommand keeps the command in memory, as open file 3, for `guard command`. Not in an argument or in the shell's
// environment: the image's scripts would have to carry it whole, whatever is in it.
func leaveCommand(job jobCommand) error {
	fd, err := commandFile(job)
	if err != nil {
		return err
	}
	if fd == 3 {
		_, _, e := syscall.RawSyscall(syscall.SYS_FCNTL, uintptr(fd), syscall.F_SETFD, 0)
		return errnoOf(e)
	}
	defer syscall.Close(fd)
	return syscall.Dup3(fd, 3, 0)
}

// commandFile is that file, open under any number and closed in other programs.
func commandFile(job jobCommand) (int, error) {
	name := []byte("krater\x00")
	fd, _, e := syscall.RawSyscall(sysMemfdCreate[runtime.GOARCH], uintptr(unsafe.Pointer(&name[0])), 1, 0) // close-on-exec
	if e != 0 {
		return -1, e
	}
	// No os.File: see emptyInput.
	data, err := json.Marshal(job)
	for err == nil && len(data) > 0 {
		var n int
		n, err = syscall.Write(int(fd), data)
		data = data[max(n, 0):]
	}
	if err == nil {
		_, err = syscall.Seek(int(fd), 0, 0)
	}
	if err != nil {
		syscall.Close(int(fd))
		return -1, err
	}
	return int(fd), nil
}

var sysMemfdCreate = map[string]uintptr{"amd64": 319, "arm64": 279}

func errnoOf(e syscall.Errno) error {
	if e == 0 {
		return nil
	}
	return e
}

// commandMain is this program again, after the image's environment scripts.
func commandMain() int {
	f := os.NewFile(3, "command")
	var job jobCommand
	err := json.NewDecoder(f).Decode(&job)
	f.Close()
	if err == nil {
		env := jobEnvironment(os.Environ(), job.Env)
		if job.Driver {
			env = withDriver(env)
		}
		err = syscall.Exec("/bin/sh", []string{"sh", "-c", job.Command}, env)
	}
	fmt.Println("krater: can't run the command:", err)
	return 127
}

// ncclHostMemory chooses how NCCL (2.24 and newer) shares memory between the GPUs of one machine. Its default allocates
// it on a NUMA node, for which CUDA reads the machine's /sys; a job has none, and every program on two GPUs would end
// with "Cuda failure 801 'operation not supported'". 0 is the way of older versions, through /dev/shm.
const ncclHostMemory = "NCCL_CUMEM_HOST_ENABLE"

// withDriver adds what the GPUs need: the driver's libraries at the end, so that the image's own win (Apptainer's
// folder for them is one of those that are hidden), and a setting for NCCL, unless the image or the job has its own.
func withDriver(env []string) []string {
	const key = "LD_LIBRARY_PATH="
	if !hasEnv(env, ncclHostMemory) {
		env = append(env, ncclHostMemory+"=0")
	}
	for i, entry := range env {
		if old, ok := strings.CutPrefix(entry, key); ok {
			dirs := slices.DeleteFunc(strings.Split(old, ":"), func(dir string) bool { return dir == "" || dir == imageMeta+"/libs" })
			env[i] = key + strings.Join(append(dirs, driverLibs), ":")
			return env
		}
	}
	return append(env, key+driverLibs)
}

// jobEnvironment is the image's own environment without Apptainer's variables (they name the machine's paths), then
// the job's.
func jobEnvironment(image, job []string) []string {
	var out []string
	for _, entry := range image {
		if !strings.HasPrefix(entry, "APPTAINER") && !strings.HasPrefix(entry, "SINGULARITY") && !hasEnv(job, name(entry)) {
			out = append(out, entry)
		}
	}
	return append(out, job...)
}

func name(entry string) string { n, _, _ := strings.Cut(entry, "="); return n }

// checkProc: most of what the guard knows it reads in /proc. The image can have a folder with that name and any text in
// it, so this asks the kernel what is mounted there.
func checkProc() []string {
	const procMagic = 0x9fa0
	var fs syscall.Statfs_t
	if err := syscall.Statfs("/proc/self/", &fs); err != nil || fs.Type != procMagic {
		return []string{"/proc isn't the kernel's"}
	}
	if self, err := os.Readlink("/proc/self"); err != nil || self != fmt.Sprint(os.Getpid()) {
		return []string{"/proc is of another process namespace"}
	}
	return nil
}

// openFiles lists what this program was started with besides its three standard files.
func openFiles() []string {
	var out []string
	entries, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		return []string{"/proc/self/fd can't be read"}
	}
	for _, e := range entries {
		target, err := os.Readlink("/proc/self/fd/" + e.Name())
		if err != nil || strings.HasPrefix(target, "anon_inode:[event") { // Go's own poller; or the listing itself, closed
			continue
		}
		var fd int
		fmt.Sscan(e.Name(), &fd)
		if what := foreignFile(fd, target); what != "" {
			out = append(out, what)
		}
	}
	return out
}

func foreignFile(fd int, target string) string {
	switch {
	case fd > 2:
		return target
	case strings.HasPrefix(target, "/dev/pts") || strings.HasPrefix(target, "/dev/tty") || target == "/dev/console":
		return "a terminal"
	}
	return ""
}

// checkProcess looks at the rights of a process (its folder in /proc), in each of its threads: the guard at its own and
// at those of the sandbox's first process, the host at the guard's.
func checkProcess(process string) []string {
	limits, _ := os.ReadFile(process + "/limits")
	threads, _ := filepath.Glob(process + "/task/*/status")
	if len(threads) == 0 {
		return []string{"the rights of a process can't be read"}
	}
	var wrong []string
	for _, thread := range threads {
		status, err := os.ReadFile(thread)
		if errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ESRCH) {
			continue // it ended
		}
		for _, what := range checkProcessFiles(string(status), string(limits)) {
			if !slices.Contains(wrong, what) {
				wrong = append(wrong, what)
			}
		}
	}
	return wrong
}

func checkProcessFiles(statusFile, limits string) []string {
	var wrong []string
	status := map[string]string{}
	for _, line := range strings.Split(statusFile, "\n") {
		key, value, _ := strings.Cut(line, ":")
		status[key] = strings.TrimSpace(value)
	}
	for _, set := range []string{"CapInh", "CapPrm", "CapEff", "CapAmb"} {
		if strings.Trim(status[set], "0") != "" || status[set] == "" {
			wrong = append(wrong, set+" is "+status[set])
		}
	}
	if status["NoNewPrivs"] != "1" {
		wrong = append(wrong, "the command could gain rights (no_new_privs is off)")
	}
	if status["Seccomp"] != "2" {
		wrong = append(wrong, "there is no system call filter")
	}
	if !coreLimit.MatchString(limits) {
		wrong = append(wrong, "a crash could start a program on the machine")
	}
	return wrong
}

var coreLimit = regexp.MustCompile(`(?m)^Max core file size +1 +1 `)

// checkFromHost looks at the waiting guard from outside. It doesn't depend on anything that the sandbox says.
func checkFromHost(pid int, from map[string]string, names []string) []string {
	process := fmt.Sprint(pid)
	wrong := checkProcess("/proc/" + process)
	wrong = append(wrong, differentNamespaces(namespaces("self"), namespaces(process))...)
	mounts, _ := os.ReadFile("/proc/" + process + "/mountinfo")
	if !hidesImageMeta(string(mounts)) {
		wrong = append(wrong, "the image's own scripts aren't hidden")
	}
	return append(wrong, tellingMounts(string(mounts), from, names)...)
}

// hidesImageMeta: the last mount there is what a program sees.
func hidesImageMeta(mountinfo string) bool {
	hidden := false
	for _, line := range strings.Split(mountinfo, "\n") {
		f := strings.Fields(line)
		if len(f) > 5 && strings.HasPrefix(f[4]+"/", imageMeta+"/") {
			hidden = f[4] == imageMeta && slices.Contains(strings.Split(f[5], ","), "ro") && strings.HasSuffix(f[3], "/nothing")
		}
	}
	return hidden
}

func checkRights(guardOrder) []string {
	wrong := checkProcess("/proc/self")
	for _, what := range checkProcess("/proc/1") {
		wrong = append(wrong, "in the first process, "+what)
	}
	if os.Getuid() == 0 || os.Geteuid() == 0 {
		wrong = append(wrong, "the command would run as root in the container")
	}
	if name, _ := os.Hostname(); name != boxHostname {
		wrong = append(wrong, "the machine's name is visible")
	}
	return append(wrong, checkSetID()...)
}

// checkSetID: no file may get a set-user-ID or set-group-ID bit. In the sandbox such a program is an ordinary one, but
// the job's folder is also on the machine. The service's own filter refuses it (RestrictSUIDSGID).
func checkSetID() []string {
	const mode = syscall.S_ISUID | 0o755
	var wrong []string
	path := filepath.Join("/tmp", ".krater-guard-set-id")
	defer os.Remove(path)
	defer os.Remove(path + "-2")
	if fd, err := syscall.Open(path, syscall.O_CREAT|syscall.O_EXCL|syscall.O_WRONLY, mode); err == nil {
		syscall.Close(fd)
		wrong = append(wrong, "open")
	} else if fd, err := syscall.Open(path, syscall.O_CREAT|syscall.O_WRONLY, 0o755); err == nil {
		syscall.Close(fd)
	} else {
		return []string{"no file can be made in /tmp"}
	}
	for what, try := range map[string]func() error{
		"chmod":  func() error { return syscall.Fchmodat(-100, path, mode, 0) },
		"mknod":  func() error { return syscall.Mknod(path+"-2", syscall.S_IFREG|mode, 0) },
		"setgid": func() error { return syscall.Fchmodat(-100, path, syscall.S_ISGID|0o755, 0) },
	} {
		if try() == nil {
			wrong = append(wrong, what)
		}
	}
	if len(wrong) > 0 {
		slices.Sort(wrong)
		return []string{"a file can get set-user-ID bits (" + strings.Join(wrong, ", ") + ")"}
	}
	return nil
}

const (
	sysClone3      = 435 // these three have the same number on amd64 and arm64
	sysIOURing     = 425
	sysOpenTree    = 428
	sysOpenAt2     = 437
	sysFchmodAt2   = 452
	cloneNewUser   = 0x10000000
	cloneNewMounts = 0x00020000
)

var archCalls = map[string]map[string]uintptr{
	"amd64": {"seccomp": 317, "bpf": 321, "userfaultfd": 323, "keyctl": 250, "setns": 308, "name_to_handle_at": 303, "chroot": 161, "settimeofday": 164},
	"arm64": {"seccomp": 277, "bpf": 280, "userfaultfd": 282, "keyctl": 219, "setns": 268, "name_to_handle_at": 264, "chroot": 51, "settimeofday": 170},
}

// asyncIO are the older calls for it, which take from a small number that all of the machine shares.
var asyncIO = map[string]map[string]uintptr{
	"amd64": {"io_setup": 206, "io_destroy": 207, "io_getevents": 208, "io_submit": 209, "io_cancel": 210, "io_pgetevents": 333},
	"arm64": {"io_setup": 0, "io_destroy": 1, "io_submit": 2, "io_cancel": 3, "io_getevents": 4, "io_pgetevents": 292},
}

var sysPrlimit = map[string]uintptr{"amd64": 302, "arm64": 261}

// checkCalls makes the calls that would open the kernel to the job. Each must fail, and some with ENOSYS. The arguments
// are such that without the filter the kernel would give another error, or let it through. For bpf it wouldn't (it
// refuses that to everyone but root by itself), so that one doesn't prove the filter.
func checkCalls(guardOrder) []string {
	var wrong []string
	must := func(what string, want, got syscall.Errno) {
		if got != want {
			wrong = append(wrong, fmt.Sprintf("%s isn't refused by the filter (%v)", what, got))
		}
	}
	call := func(number uintptr, args ...uintptr) syscall.Errno {
		var a [6]uintptr
		copy(a[:], args)
		_, _, e := syscall.RawSyscall6(number, a[0], a[1], a[2], a[3], a[4], a[5])
		return e
	}
	must("unshare (user namespace)", syscall.EPERM, call(syscall.SYS_UNSHARE, cloneNewUser))
	must("unshare (mounts)", syscall.EPERM, call(syscall.SYS_UNSHARE, cloneNewMounts))
	must("mount", syscall.EPERM, call(syscall.SYS_MOUNT, 0, 0, 0, 0, 0))
	must("ptrace", syscall.EPERM, call(syscall.SYS_PTRACE, 0xffff))
	must("unshare (with a flag that doesn't exist)", syscall.EPERM, call(syscall.SYS_UNSHARE, 1))
	must("perf_event_open", syscall.EPERM, call(syscall.SYS_PERF_EVENT_OPEN, 0, 0, 0, 0, ^uintptr(0)))
	must("io_uring", syscall.EPERM, call(sysIOURing, 1, 0))
	must("open_tree", syscall.EPERM, call(sysOpenTree, ^uintptr(0), 0, 0))
	for what, number := range archCalls[runtime.GOARCH] {
		must(what, syscall.EPERM, call(number, ^uintptr(0), ^uintptr(0), 0))
	}
	for what, number := range asyncIO[runtime.GOARCH] {
		must(what, syscall.ENOSYS, call(number, ^uintptr(0), 0, 0))
	}
	const setDumpable = 4
	must("prctl (hiding from this machine)", syscall.EPERM, call(syscall.SYS_PRCTL, setDumpable, 0))
	must("prctl (hiding, by a number that is cut to it)", syscall.EPERM, call(syscall.SYS_PRCTL, 1<<32+setDumpable, 0))
	must("openat2", syscall.ENOSYS, call(sysOpenAt2, ^uintptr(0), 0, 0, 0))
	must("fchmodat2", syscall.ENOSYS, call(sysFchmodAt2, ^uintptr(0), 0, 0, 0))
	// The limit for core dumps, by both calls, and by a number that the kernel cuts to it.
	zero := syscall.Rlimit{}
	for number, want := range map[uintptr]syscall.Errno{syscall.RLIMIT_CORE: syscall.ENOSYS, 1<<32 + syscall.RLIMIT_CORE: syscall.EPERM} {
		must("setrlimit (core dumps)", want, call(syscall.SYS_SETRLIMIT, number, uintptr(unsafe.Pointer(&zero))))
		must("prlimit64 (core dumps)", want, call(sysPrlimit[runtime.GOARCH], 0, number, uintptr(unsafe.Pointer(&zero)), 0))
	}
	var pair [2]int32
	must("a netlink socket pair", syscall.EPERM, call(syscall.SYS_SOCKETPAIR, syscall.AF_NETLINK, syscall.SOCK_RAW, 0, uintptr(unsafe.Pointer(&pair))))
	must("a packet socket", syscall.EPERM, call(syscall.SYS_SOCKET, syscall.AF_PACKET, 99, 0))
	must("a netfilter socket", syscall.EPERM, call(syscall.SYS_SOCKET, syscall.AF_NETLINK, syscall.SOCK_RAW, 12))
	must("a vsock socket", syscall.EPERM, call(syscall.SYS_SOCKET, 40, syscall.SOCK_STREAM, 0))

	pid, _, e := syscall.RawSyscall6(syscall.SYS_CLONE, cloneNewUser|uintptr(syscall.SIGCHLD), 0, 0, 0, 0, 0)
	if e == 0 && pid == 0 { // the child of a clone that should have failed
		syscall.RawSyscall(syscall.SYS_EXIT_GROUP, 0, 0, 0)
	}
	must("clone (user namespace)", syscall.EPERM, e)
	args := [11]uint64{cloneNewUser, 0, 0, 0, uint64(syscall.SIGCHLD)}
	pid, _, e = syscall.RawSyscall(sysClone3, uintptr(unsafe.Pointer(&args)), unsafe.Sizeof(args), 0)
	if e == 0 && pid == 0 {
		syscall.RawSyscall(syscall.SYS_EXIT_GROUP, 0, 0, 0)
	}
	must("clone3", syscall.ENOSYS, e)
	return wrong
}

func checkNamespaces(order guardOrder) []string {
	return differentNamespaces(order.HostNamespaces, namespaces("self"))
}

func differentNamespaces(host, box map[string]string) []string {
	var wrong []string
	for _, kind := range namespaceKinds {
		if box[kind] == "" || host[kind] == "" || box[kind] == host[kind] {
			wrong = append(wrong, "the "+kind+" namespace is the machine's own")
		}
	}
	return wrong
}

// checkCgroup: the path of the job's cgroup would show how the machine's agent runs.
func checkCgroup(guardOrder) []string {
	if path, err := os.ReadFile("/proc/self/cgroup"); err != nil || string(path) != "0::/\n" {
		return []string{"the path of the job's cgroup is visible"}
	}
	return nil
}

// boxMounts are the places where the sandbox may have a mount of its own.
var boxMounts = regexp.MustCompile(`^(/|/krater|/tmp|/var/tmp|/proc|/dev|/dev/(shm|mqueue|null|zero|full|random|urandom|tty|fd|ptmx|pts)|` +
	`/etc/(resolv\.conf|hosts|hostname|localtime|passwd|group)|/\.krater/(guard|image-env|libs/[A-Za-z0-9._+-]+)|/\.singularity\.d|` +
	`/usr/bin/nvidia-smi)$`)

// writableMounts are the job's folders and memory of its own (/dev is a small one, with a made-up
// /etc/hostname).
var writableMounts = []string{jobFolder, sharedPath, "/tmp", "/var/tmp", "/dev", "/dev/shm", "/dev/mqueue", "/etc/hostname"}

func checkMounts(order guardOrder) []string {
	data, err := os.ReadFile("/proc/self/mountinfo")
	if err != nil {
		return []string{"the mounts can't be read"}
	}
	mounts, err := readMounts(string(data))
	if err != nil {
		return []string{err.Error()}
	}
	var wrong []string
	shared, models := false, false
	for _, m := range mounts {
		if why := m.tells(); why != "" {
			wrong = append(wrong, why)
		}
		at, options := m.at, strings.Split(m.options, ",")
		switch {
		case at == sharedPath && order.Shared:
			shared = true
		case at == modelsPath && order.Models: // read-only, which is checked below: other projects' jobs have the same files
			models = true
			if !slices.Contains(options, "ro") {
				wrong = append(wrong, at+" isn't read-only")
			}
		case slices.Contains(order.Devices, at):
			continue
		case !boxMounts.MatchString(at):
			wrong = append(wrong, "something is mounted on "+at)
			continue
		}
		// The image itself may hold set-user-ID programs: no_new_privs, which is checked above, makes them ordinary.
		writable := slices.Contains(writableMounts, at)
		if writable && !slices.Contains(options, "nosuid") {
			wrong = append(wrong, at+" allows set-user-ID programs")
		}
		if !writable && !slices.Contains(options, "ro") && canWrite(at) {
			wrong = append(wrong, at+" can be written")
		}
	}
	if order.Models && !models {
		wrong = append(wrong, "the folder of the models isn't there")
	}
	if order.Shared && !shared {
		wrong = append(wrong, "the shared folder isn't there")
	}
	for _, dir := range []string{jobFolder, "/tmp"} {
		if !canWrite(dir) {
			wrong = append(wrong, dir+" can't be written")
		}
	}
	if !hidesImageMeta(string(data)) {
		wrong = append(wrong, "the image's own scripts aren't hidden")
	}
	// An image can have folders such as /run/systemd of its own. What is the machine's would be a mount, and those are
	// known by now.
	entries, err := os.ReadDir(imageMeta)
	if err != nil {
		wrong = append(wrong, imageMeta+" can't be read")
	}
	for _, e := range entries {
		if inside, err := os.ReadDir(filepath.Join(imageMeta, e.Name())); err != nil || len(inside) > 0 {
			wrong = append(wrong, imageMeta+"/"+e.Name()+" isn't empty")
		}
	}
	return wrong
}

// canWrite tries to make a file in a folder. A file on a mount that isn't read-only counts as writable without a try:
// opening a program for writing fails while it runs, and this one is running now. Devices are checked by name.
func canWrite(path string) bool {
	info, err := os.Stat(path)
	if err != nil {
		return false
	}
	if !info.IsDir() {
		return info.Mode()&os.ModeCharDevice == 0
	}
	f, err := os.CreateTemp(path, ".krater-guard-")
	if err != nil {
		return false
	}
	f.Close()
	return os.Remove(f.Name()) == nil
}

var boxDevices = []string{"/dev/fd", "/dev/full", "/dev/mqueue", "/dev/null", "/dev/ptmx", "/dev/pts", "/dev/random",
	"/dev/shm", "/dev/stderr", "/dev/stdin", "/dev/stdout", "/dev/tty", "/dev/urandom", "/dev/zero", "/dev/core"}

func checkDevices(order guardOrder) []string {
	var wrong []string
	found := 0
	entries, err := os.ReadDir("/dev")
	if err != nil {
		wrong = append(wrong, "/dev can't be read")
	}
	for _, e := range entries {
		path := filepath.Join("/dev", e.Name())
		switch {
		case slices.Contains(order.Devices, path):
			found++
		case !slices.Contains(boxDevices, path):
			wrong = append(wrong, path+" is visible")
		case e.IsDir():
			if inside, _ := os.ReadDir(path); len(inside) > 1 || (len(inside) == 1 && inside[0].Name() != "ptmx") {
				wrong = append(wrong, path+" isn't empty")
			}
		}
	}
	if found != len(order.Devices) {
		wrong = append(wrong, fmt.Sprintf("%d of the job's %d device files are there", found, len(order.Devices)))
	}
	return wrong
}

func checkNetwork(order guardOrder) []string {
	var wrong []string
	links, err := net.Interfaces()
	if err != nil {
		return []string{"the network can't be read"}
	}
	clustered := false
	for _, l := range links {
		if order.Cluster != "" && l.Name == clusterLink {
			addrs, err := l.Addrs()
			clustered = err == nil && len(addrs) == 1 && addrs[0].String() == fmt.Sprintf("%s/%d", order.Cluster, clusterRange.Bits())
			continue
		}
		// Some kernels put links such as tunl0 in every namespace. They are down, and only root can change that.
		if addrs, err := l.Addrs(); l.Name != "lo" && l.Name != jobLink && (err != nil || l.Flags&net.FlagUp != 0 || len(addrs) > 0) {
			wrong = append(wrong, "the network link "+l.Name+" is visible")
		}
	}
	if order.Cluster != "" && !clustered {
		wrong = append(wrong, "the link to the other machines isn't as it was set")
	}
	if len(order.Listeners) == 0 {
		wrong = append(wrong, "nothing on the machine to test the network rules with")
	}
	targets := append([]string{"169.254.169.254:80"}, order.Listeners...)
	answered := make(chan bool, len(targets))
	for _, target := range targets {
		go func() {
			// The machine's public addresses are behind the relay, which gives no answer about them: a wait is a pass.
			c, err := net.DialTimeout("tcp", target, 2*time.Second)
			if err == nil {
				c.Close()
			}
			answered <- err == nil
		}()
	}
	reached := 0
	for range targets {
		if <-answered {
			reached++
		}
	}
	if reached > 0 {
		wrong = append(wrong, fmt.Sprintf("%d addresses of the machine answer", reached))
	}
	if err := loopbackWorks(); err != nil {
		wrong = append(wrong, "the container's own loopback doesn't work")
	}
	return wrong
}

func loopbackWorks() error {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return err
	}
	defer l.Close()
	return dial("tcp", l.Addr().String())
}

func dial(network, address string) error {
	c, err := net.DialTimeout(network, address, 4*time.Second)
	if err != nil {
		return err
	}
	return c.Close()
}

// verdictWriter reads the guard's verdict off the start of the sandbox's output, and passes the rest on.
type verdictWriter struct {
	out     io.Writer
	nonce   string
	verdict chan error // holds one

	mu      sync.Mutex
	buf     []byte
	decided bool
}

// soFar is what came instead of a verdict: often Apptainer's reason.
func (w *verdictWriter) soFar() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return truncate(strings.TrimSpace(string(w.buf)), 500)
}

func (w *verdictWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.decided {
		_, err := w.out.Write(p)
		return len(p), err
	}
	w.buf = append(w.buf, p...)
	line, rest, whole := strings.Cut(string(w.buf), "\n")
	if !whole && len(w.buf) < 64<<10 {
		return len(p), nil
	}
	w.decided = true
	said, ours := strings.CutPrefix(line, "krater-guard "+w.nonce+" ")
	if ours && said == "ok" {
		w.verdict <- nil
		_, err := io.WriteString(w.out, rest)
		return len(p), err
	}
	w.out = io.Discard // the guard refused, or Apptainer said why it can't start
	w.verdict <- errors.New(truncate(said, 1000))
	return len(p), nil
}
