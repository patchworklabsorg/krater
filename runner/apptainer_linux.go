package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

// Absolute paths, so that nobody's PATH decides what runs.
const (
	apptainerPath = "/usr/bin/apptainer"
	nftPath       = "/usr/sbin/nft"
	ipPath        = "/usr/sbin/ip"
	wgPath        = "/usr/bin/wg"
	apptainerLibs = "/usr/libexec/apptainer/bin"
	nvidiaSMIPath = "/usr/bin/nvidia-smi"
)

// apptainerConf replaces the machine's own apptainer.conf, so its admin's bind paths and options don't reach a job.
// No setuid mode; none of the machine's /home, /sys, /etc/passwd or /etc/resolv.conf; only SIF images.
const apptainerConf = `allow setuid = no
allow pid ns = yes
allow user ns = yes
config passwd = no
config group = no
config resolv_conf = no
mount proc = yes
mount sys = no
mount dev = minimal
mount devpts = no
mount home = no
mount tmp = yes
mount hostfs = no
user bind control = yes
enable fusemount = no
enable overlay = yes
enable underlay = yes
mount slave = yes
allow container sif = yes
allow container encrypted = no
allow container squashfs = no
allow container extfs = no
allow container dir = no
sessiondir max size = 64
always use nv = no
always use rocm = no
`

// conf is apptainerConf, and for a job with a shell also a terminal of the sandbox's own (devpts).
func (b *apptainerBox) conf() []byte {
	if b.hasTerminals() {
		return []byte(strings.Replace(apptainerConf, "mount devpts = no\n", "mount devpts = yes\n", 1))
	}
	return []byte(apptainerConf)
}

func (b *apptainerBox) hasTerminals() bool { return b.Shell != nil || b.testShell }

// apptainerBox starts a job's command with Apptainer, from a SIF file, as a normal user (docs/compute/runner.md "The
// sandbox").
type apptainerBox struct {
	Exe       string // this program: the net stage on the host and the guard in the sandbox
	SIF       string
	Data      string // bound at /krater: the only folder of the host's that the job can write, with Shared
	Work      string // its /tmp and /var/tmp
	Run       string // files of the runner's for one start; the job never sees this folder
	Shared    string // the project's shared folder, or blank
	Models    string // the job's links to files of public models, which it sees at modelsPath and can't write; or blank
	SharedEnv []string
	Shell     *shellHost // of a job that may have a shell (shell.go); nil: no terminals, and nothing comes in
	GPUs      []GPUDevice
	Cgroup    cgroup
	Limits    Limits
	Site      []string     // the site's networks, besides those the machine shows
	Check     func() error // says if the SIF file is the right one, before it is blamed; optional
	Resolvers []string
	Relay     *relayPlace
	// Called when a protection goes away under a running job.
	Lost func(why string)
	// Tests weaken the sandbox here, to see that it is refused.
	alter      func(args []string) []string
	alterOrder func(*guardOrder)
	// Set by sandbox-check: the guard tries to get out, and no command runs.
	escape        *escapeTargets
	manyTerminals bool   // leaves out the limit on them
	testShell     bool   // also with the shell on
	nonce         string // of the last start

	mu       sync.Mutex
	starting bool
	aborted  bool
	links    *jobLinks
	peers    peerLinks  // of links, while the command runs
	traffic  jobTraffic // over all the links that the job had
	linked   func(context.Context, peerNetwork) error
	cancel   context.CancelFunc // of what `linked` does now
	team     *clusterPlan       // the other machines of a cluster job; nil: none
	copied   <-chan struct{}    // closed when all output has been passed on
	keeper   *keeper
}

func (b *apptainerBox) Path(host string) string {
	if rel, err := filepath.Rel(b.Data, host); err == nil && !strings.HasPrefix(rel, "..") {
		return filepath.Join(jobFolder, rel)
	}
	return jobFolder
}

var errAborted = errors.New("the job was stopped before its command ran")

// Start runs the command in the job's image. When that doesn't start, a small image of the runner's own tells whose
// fault it is: if that one starts, the machine is well and the job's image isn't.
func (b *apptainerBox) Start(command string, env []string, out io.Writer) (*exec.Cmd, error) {
	cmd, ofImage, err := b.start(b.SIF, command, env, out)
	if err == nil || !ofImage {
		return cmd, err
	}
	journalf("the sandbox didn't start: %v", err)
	if err := b.preflight(); err != nil {
		return nil, err
	}
	if b.Check != nil {
		if err := b.Check(); err != nil {
			return nil, err
		}
	}
	// Once more, so that a hiccup of the machine's doesn't count against the job.
	cmd, ofImage, err = b.start(b.SIF, command, env, out)
	if err != nil && ofImage {
		journalf("the image doesn't start: %v", err)
		err = errJobFault // without the details, because this goes to the job's log
	}
	return cmd, err
}

// preflight starts the sandbox with an image of the runner's own and no command: only the guard runs. A machine that
// can't protect itself fails here, whatever the job's image is.
func (b *apptainerBox) preflight() error {
	sif, err := b.buildProbe()
	if err != nil {
		return err
	}
	cmd, _, err := b.start(sif, "", nil, io.Discard)
	if err != nil {
		return err
	}
	err = cmd.Wait()
	return errors.Join(err, b.end())
}

// buildProbe makes a SIF file with nothing in it.
func (b *apptainerBox) buildProbe() (string, error) {
	empty, sif := filepath.Join(b.Run, "probe"), filepath.Join(b.Run, "probe.sif")
	if err := os.MkdirAll(empty, 0o700); err != nil {
		return "", err
	}
	if err := os.WriteFile(filepath.Join(b.Run, "apptainer.conf"), b.conf(), 0o600); err != nil {
		return "", err
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, apptainerPath, "--quiet", "--config", filepath.Join(b.Run, "apptainer.conf"),
		"build", "--force", sif, empty)
	cmd.Env, cmd.Dir = b.hostEnv(), b.Run
	if out, err := cmd.CombinedOutput(); err != nil {
		return "", fmt.Errorf("Apptainer can't build an image to test with: %w: %s", err, truncate(string(out), 500))
	}
	return sif, nil
}

// hostEnv is all that Apptainer itself gets of an environment.
func (b *apptainerBox) hostEnv() []string {
	return []string{"PATH=/usr/bin:/bin:/usr/sbin:/sbin", "HOME=" + b.Run, "APPTAINER_CONFIGDIR=" + b.Run,
		"XDG_RUNTIME_DIR=" + b.Run, "TMPDIR=" + b.Run}
}

// Abort ends a start that is under way, and lets none begin. It leaves a command that runs alone.
func (b *apptainerBox) Abort() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.aborted = true
	if b.cancel != nil {
		b.cancel()
	}
	if b.starting {
		_ = b.Cgroup.child("box").write("cgroup.kill", "1")
	}
}

func (b *apptainerBox) isAborted() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.aborted
}

// start says, with an error, if the image can be the reason for it.
func (b *apptainerBox) start(sif, command string, env []string, out io.Writer) (cmd *exec.Cmd, ofImage bool, err error) {
	b.mu.Lock()
	if b.aborted {
		b.mu.Unlock()
		return nil, false, errAborted
	}
	b.starting = true
	team := b.team
	b.mu.Unlock()
	if command == "" {
		team = nil // only the sandbox itself is tried
	}
	defer func() {
		b.mu.Lock()
		b.starting = false
		if b.aborted && err != nil {
			ofImage, err = false, errAborted
		}
		b.mu.Unlock()
	}()

	names := privateNames()
	for _, path := range []string{b.Exe, sif, b.Data, b.Work, b.Run, b.Shared, b.Models} {
		if path != "" {
			if err := checkPath(path, names); err != nil {
				return nil, false, err
			}
		}
	}
	if os.Getuid() == 0 {
		return nil, false, errors.New("jobs never run as root: give the agent a user of its own")
	}
	if b.Relay == nil {
		return nil, false, errors.New("there is no relay, and a job has no other way out")
	}
	if err := b.Cgroup.checkLimits(b.Limits); err != nil {
		return nil, false, err
	}
	if err := b.keep(); err != nil {
		return nil, false, err
	}
	host, err := hostNetworks()
	if err != nil {
		return nil, false, err
	}
	plan, err := planNetwork(host, b.Site, b.Resolvers)
	if err != nil {
		return nil, false, err
	}
	plan.Cluster = team != nil
	root, err := sifRoot(sif)
	if err != nil {
		return nil, true, err // Start looks if it is the right file
	}
	devices, argv, err := b.prepare(sif, root, command != "", plan, team)
	if err != nil {
		return nil, false, err
	}
	listeners, err := listenOnHost()
	if err != nil {
		return nil, false, err
	}
	defer listeners.Close() // the guard has tried them by the time this returns

	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return nil, false, err
	}
	order := guardOrder{Nonce: hex.EncodeToString(nonce), Command: command, Env: slices.Concat(env, b.SharedEnv),
		HostNamespaces: namespaces("self"), Listeners: listeners.Addresses, Devices: devices, Shared: b.Shared != "",
		Models: b.Models != "",
		Escape: b.escape, Shell: b.hasTerminals()}
	if team != nil {
		order.Cluster = clusterAddress(team.Number).String()
	}
	if b.alterOrder != nil {
		b.alterOrder(&order)
	}
	b.nonce = order.Nonce
	data, err := json.Marshal(order)
	if err != nil {
		return nil, false, err
	}
	// Of a job with a shell it is a socket pair, which the guard leaves to the helper (shell_linux.go).
	withShell := b.Shell != nil && command != ""
	stdinR, stdinW, err := inputFor(withShell)
	if err != nil {
		return nil, false, err
	}
	kept := false
	defer func() {
		if !kept {
			stdinW.Close()
		}
	}()
	outR, outW, err := os.Pipe()
	if err != nil {
		stdinR.Close()
		return nil, false, err
	}
	verdict := &verdictWriter{out: out, nonce: order.Nonce, verdict: make(chan error, 1)}
	copied := make(chan struct{})
	go func() {
		defer close(copied)
		_, _ = io.Copy(verdict, outR)
		outR.Close()
	}()
	cmd, links, err := b.startNetStage(plan, team, argv, b.hostEnv(), stdinR, outW)
	stdinR.Close()
	outW.Close()
	if err != nil {
		select { // a last word, for example of a crash
		case <-copied:
		case <-time.After(time.Second):
		}
		return nil, false, fmt.Errorf("%w%s", err, after(verdict.soFar()))
	}
	b.mu.Lock()
	b.copied, b.links = copied, links
	b.mu.Unlock()
	refuse := func(err error) (*exec.Cmd, bool, error) {
		if errors.Is(err, errEnded) {
			err = fmt.Errorf("%w: %s", err, howItEnded(b.Cgroup.child("box"), cmd))
		}
		if killed := b.end(); killed != nil {
			return nil, false, errors.Join(err, killed)
		}
		_ = cmd.Wait()
		return nil, true, err
	}
	if team != nil {
		if err := b.meet(links); err != nil {
			cmd, _, err := refuse(err)
			return cmd, false, err // the image has nothing to do with it
		}
	}
	// Nothing in the sandbox is believed before the host itself has seen that the runner's own program is what waits
	// there, with every protection on and no program of the image's beside it. Only then it gets the order, with the
	// secrets and the number that its verdict must have.
	if err := b.waitForGuard(copied, names); err != nil {
		if said := verdict.soFar(); said != "" {
			err = fmt.Errorf("%w: %s", err, said)
		}
		return refuse(err)
	}
	_ = stdinW.SetWriteDeadline(time.Now().Add(time.Minute))
	if _, err := stdinW.Write(data); err != nil {
		return refuse(fmt.Errorf("the guard took no order: %w", err))
	}
	if !withShell {
		stdinW.Close()
	}
	select {
	case err = <-verdict.verdict:
	case <-copied: // the output ended: a verdict in it is there by now
		select {
		case err = <-verdict.verdict:
		default:
			err = errors.New("the sandbox ended without a verdict: " + verdict.soFar())
		}
	case <-time.After(time.Minute):
		err = errors.New("the guard gave no verdict in a minute")
	}
	if err != nil {
		return refuse(err)
	}
	b.mu.Lock()
	b.peers = links.peers
	b.mu.Unlock()
	if withShell {
		kept = true
		b.Shell.attach(stdinW, order.command())
	}
	return cmd, false, nil
}

// inputFor makes the guard's standard input, and the runner's end of it.
func inputFor(shell bool) (*os.File, net.Conn, error) {
	if !shell {
		r, w, err := os.Pipe()
		if err != nil {
			return nil, nil, err
		}
		return r, pipeEnd{w}, nil
	}
	pair, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil, nil, err
	}
	theirs, ours := os.NewFile(uintptr(pair[0]), "guard"), os.NewFile(uintptr(pair[1]), "runner")
	defer ours.Close()
	conn, err := net.FileConn(ours) // a copy
	if err != nil {
		theirs.Close()
		return nil, nil, err
	}
	return theirs, conn, nil
}

// pipeEnd is a pipe where a connection is asked for: only what start uses.
type pipeEnd struct{ *os.File }

func (pipeEnd) LocalAddr() net.Addr  { return nil }
func (pipeEnd) RemoteAddr() net.Addr { return nil }

var errEnded = errors.New("the sandbox ended before it was checked")

var guardPatience = 3 * time.Minute // a variable for the tests

// waitForGuard finds the guard in the job's cgroup and looks at it from outside.
func (b *apptainerBox) waitForGuard(ended <-chan struct{}, names []string) error {
	self, err := os.Stat(b.Exe)
	if err != nil {
		return err
	}
	helpers := []os.FileInfo{}
	for _, pattern := range []string{apptainerPath, apptainerLibs + "/*"} {
		paths, _ := filepath.Glob(pattern)
		for _, path := range paths {
			if info, err := os.Stat(path); err == nil {
				helpers = append(helpers, info)
			}
		}
	}
	box := b.Cgroup.child("box")
	for end := time.Now().Add(guardPatience); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		select {
		case <-ended:
			return errEnded
		default:
		}
		pids, err := box.pids()
		if err != nil {
			return err
		}
		for _, pid := range pids {
			if program, err := os.Stat(procFile(pid, "exe")); err != nil || !os.SameFile(program, self) || !isGuard(pid) {
				continue
			}
			// Until it has its order it only waits, so what is true now stays true.
			var wrong []string
			for _, other := range pids {
				program, err := os.Stat(procFile(other, "exe"))
				if errors.Is(err, os.ErrNotExist) || other == pid {
					continue // it ended meanwhile
				}
				if err != nil || !slices.ContainsFunc(helpers, func(h os.FileInfo) bool { return os.SameFile(h, program) }) {
					wrong = append(wrong, "a program runs beside the guard before the sandbox is checked")
				}
			}
			if b.hasTerminals() && len(wrong) == 0 && !b.manyTerminals {
				if err := limitTerminals(pid); err != nil {
					return err
				}
			}
			wrong = append(wrong, checkFromHost(pid, b.mountedFrom(), names)...)
			if b.hasTerminals() || b.escape != nil {
				mounts, _ := os.ReadFile(fmt.Sprintf("/proc/%d/mountinfo", pid))
				wrong = append(wrong, hostTerminals(string(mounts), b.hasTerminals())...)
			}
			if len(wrong) > 0 {
				return errors.New(strings.Join(wrong, "; "))
			}
			return nil
		}
	}
	return fmt.Errorf("the sandbox didn't start in %s", guardPatience)
}

// mountedFrom is where on the host the runner's own mounts are from.
func (b *apptainerBox) mountedFrom() map[string]string {
	return map[string]string{jobFolder: b.Data, sharedPath: b.Shared, modelsPath: b.Models, guardPath: b.Exe, "/tmp": filepath.Join(b.Work, "tmp"),
		"/var/tmp": filepath.Join(b.Work, "var_tmp"), "/etc/hosts": filepath.Join(b.Run, "hosts"),
		"/etc/resolv.conf": filepath.Join(b.Run, "resolv.conf"), imageMeta: filepath.Join(b.Run, "nothing")}
}

func procFile(pid int, name string) string { return "/proc/" + strconv.Itoa(pid) + "/" + name }

func isGuard(pid int) bool {
	line, _ := os.ReadFile(procFile(pid, "cmdline"))
	return string(line) == guardPath+"\x00guard\x00"
}

// prepare writes the files for one start and returns the GPU device files and Apptainer's command line.
func (b *apptainerBox) prepare(sif string, root int, withEnv bool, plan netPlan, team *clusterPlan) ([]string, []string, error) {
	profile, err := seccompProfile(runtime.GOARCH)
	if err != nil {
		return nil, nil, err
	}
	var resolv strings.Builder
	for _, r := range plan.Resolvers {
		fmt.Fprintf(&resolv, "nameserver %s\n", r)
	}
	files := map[string][]byte{
		"apptainer.conf": b.conf(), "seccomp.json": profile, "resolv.conf": []byte(resolv.String()),
		"hosts": []byte("127.0.0.1 localhost " + boxHostname + "\n"),
	}
	if team != nil {
		files["hosts"] = []byte(team.hosts())
	}
	args := []string{apptainerPath, "--quiet", "--config", filepath.Join(b.Run, "apptainer.conf"), "exec",
		"--userns", "--containall", "--no-home", "--cleanenv", "--no-eval", "--uts", "--hostname", boxHostname, "--no-privs",
		"--no-mount", "bind-paths", "--security", "seccomp:" + filepath.Join(b.Run, "seccomp.json"),
		"--home", b.Data + ":" + jobFolder, "--workdir", b.Work, "--pwd", jobFolder,
		"--bind", b.Data + ":" + jobFolder,
		"--bind", filepath.Join(b.Run, "resolv.conf") + ":/etc/resolv.conf:ro",
		"--bind", filepath.Join(b.Run, "hosts") + ":/etc/hosts:ro",
		"--bind", b.Exe + ":" + guardPath + ":ro",
		// Apptainer runs programs and scripts that it finds there in the image, before the guard. So it finds nothing. The
		// image's environment is mounted apart, for after the guard.
		"--bind", filepath.Join(b.Run, "nothing") + ":" + imageMeta + ":ro",
	}
	for _, dir := range []string{"env", "libs"} { // Apptainer wants to see these two
		if err := os.MkdirAll(filepath.Join(b.Run, "nothing", dir), 0o700); err != nil {
			return nil, nil, err
		}
	}
	if withEnv {
		args = append(args, "--bind", fmt.Sprintf("%s:%s:id=%d,image-src=%s/env,ro", sif, imageEnv, root, imageMeta))
	}
	if b.Shared != "" {
		args = append(args, "--bind", b.Shared+":"+sharedPath)
	}
	if b.Models != "" {
		args = append(args, "--bind", b.Models+":"+modelsPath+":ro")
	}
	var devices []string
	if len(b.GPUs) > 0 {
		spec, nodes, err := gpuSpec(b.GPUs)
		if err != nil {
			return nil, nil, err
		}
		devices = nodes
		files["cdi/krater.json"] = spec
		args = append(args, "--cdi-dirs", filepath.Join(b.Run, "cdi"), "--device", "krater.local/gpu=job")
	}
	for name, data := range files {
		path := filepath.Join(b.Run, name)
		if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
			return nil, nil, err
		}
		if err := os.WriteFile(path, data, 0o600); err != nil {
			return nil, nil, err
		}
	}
	if b.alter != nil {
		args = b.alter(args)
	}
	return devices, append(args, sif, guardPath, "guard"), nil
}

// Terminate sends SIGTERM once to every process of the job: those in the sandbox's process namespace, without its
// first one, which is Apptainer's.
func (b *apptainerBox) Terminate(*exec.Cmd) {
	pids, err := b.Cgroup.child("box").pids()
	if err != nil {
		journalf("can't ask the command to stop: %v", err)
	}
	for _, pid := range pids {
		if innerPID(pid) > 1 {
			_ = syscall.Kill(pid, syscall.SIGTERM)
		}
	}
}

// innerPID is a process's number in the innermost process namespace, or 0 when it is in the runner's own.
func innerPID(pid int) int {
	data, err := os.ReadFile(procFile(pid, "status"))
	if err != nil {
		return 0
	}
	for _, line := range bytes.Split(data, []byte("\n")) {
		if numbers, ok := bytes.CutPrefix(line, []byte("NSpid:")); ok {
			f := bytes.Fields(numbers)
			if len(f) < 2 {
				return 0
			}
			n, _ := strconv.Atoi(string(f[len(f)-1]))
			return n
		}
	}
	return 0
}

// Kill also waits for the last of the command's output.
func (b *apptainerBox) Kill(*exec.Cmd) {
	if err := b.end(); err != nil {
		journalf("%v", err)
	}
}

// end ends everything in the sandbox and then its link. It fails when something is left.
func (b *apptainerBox) end() error {
	b.mu.Lock()
	copied, links := b.copied, b.links
	b.links, b.peers = nil, nil
	b.mu.Unlock()
	b.Shell.detach()
	err := b.Cgroup.child("box").kill(20 * time.Second)
	if links != nil {
		links.Close()
	}
	if copied != nil {
		select {
		case <-copied:
		case <-time.After(10 * time.Second):
		}
	}
	return err
}

// Close is the end of the box itself, after the last job in it.
func (b *apptainerBox) Close() error {
	err := b.end()
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.keeper != nil && err == nil {
		b.keeper.release()
		b.keeper = nil
	}
	return err
}

// keeper is a process that outlives the runner for a moment: when the runner is killed, for example because the machine
// has no memory left, the keeper ends the job. It holds one end of a pipe and the switch of the job's cgroup.
type keeper struct {
	pipe    *os.File
	leaving atomic.Bool
	gone    chan struct{}
}

func (b *apptainerBox) keep() error {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.keeper != nil {
		return nil
	}
	theirs, ours, err := os.Pipe()
	if err != nil {
		return err
	}
	defer theirs.Close()
	kill, err := os.OpenFile(filepath.Join(string(b.Cgroup.child("box")), "cgroup.kill"), os.O_WRONLY, 0)
	if err != nil {
		ours.Close()
		return fmt.Errorf("the job's cgroup has no switch to end it: %w", err)
	}
	defer kill.Close()
	cmd := exec.Command(b.Exe, "keeper")
	cmd.Env, cmd.Dir = []string{}, "/"
	cmd.ExtraFiles = []*os.File{theirs, kill}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	dir, err := b.Cgroup.child("keeper").into(cmd.SysProcAttr)
	if err == nil {
		err = cmd.Start()
		dir.Close()
	}
	if err != nil {
		ours.Close()
		return fmt.Errorf("can't start what ends the job if the runner dies: %w", err)
	}
	k := &keeper{pipe: ours, gone: make(chan struct{})}
	b.keeper = k
	go func() {
		_ = cmd.Wait()
		close(k.gone)
		if !k.leaving.Load() && b.Lost != nil {
			b.Lost("what ends the job if the runner dies has ended itself")
		}
	}()
	return nil
}

func (k *keeper) release() {
	k.leaving.Store(true)
	k.pipe.Close()
	select {
	case <-k.gone:
	case <-time.After(5 * time.Second):
	}
}

func keeperMain() int {
	signal.Ignore(syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP)
	_, _ = io.Copy(io.Discard, os.NewFile(3, "runner")) // ends when the runner does
	if _, err := os.NewFile(4, "switch").WriteString("1"); err != nil {
		return 1
	}
	return 0
}

// The driver's libraries that a CUDA program needs. They must match the kernel's driver, so they come from the host.
// A name that ends with a dot stands for one with the driver's version after it.
var driverLibraries = []string{"libcuda.so.1", "libnvidia-ml.so.1", "libnvidia-ptxjitcompiler.so.1", "libnvidia-nvvm.so.4",
	"libnvidia-gpucomp.so.", "libcudadebugger.so.1", "libnvidia-opencl.so.1", "libnvidia-encode.so.1", "libnvcuvid.so.1"}

// gpuSpec describes the job's GPUs in CDI, the container device interface. Apptainer's --nv would give the job every
// GPU of the machine, its display and the driver's sockets.
func gpuSpec(gpus []GPUDevice) ([]byte, []string, error) {
	nodes := []string{"nvidiactl", "nvidia-uvm"}
	for _, g := range gpus {
		nodes = append(nodes, "nvidia"+strconv.Itoa(g.Minor))
	}
	var devices []string
	var specs []map[string]any
	for _, node := range nodes {
		path := "/dev/" + node
		info, err := os.Stat(path)
		if err != nil || info.Mode()&os.ModeCharDevice == 0 {
			return nil, nil, fmt.Errorf("the GPU driver's device file %s isn't there", node)
		}
		devices = append(devices, path)
		specs = append(specs, map[string]any{"path": path})
	}
	var mounts []map[string]any
	add := func(from, to string) {
		mounts = append(mounts, map[string]any{"hostPath": from, "containerPath": to,
			"options": []string{"ro", "nosuid", "nodev", "bind"}})
	}
	cache, err := exec.Command("/sbin/ldconfig", "-p").Output()
	if err != nil {
		return nil, nil, fmt.Errorf("can't list the machine's libraries: %w", err)
	}
	libs := findLibraries(string(cache), runtime.GOARCH)
	if libs["libcuda.so.1"] == "" {
		return nil, nil, errors.New("the GPU driver's CUDA library isn't installed")
	}
	for name, path := range libs {
		add(path, driverLibs+"/"+name)
	}
	if fileExists(nvidiaSMIPath) {
		add(nvidiaSMIPath, "/usr/bin/nvidia-smi")
	}
	data, err := json.Marshal(map[string]any{
		"cdiVersion": "0.6.0", "kind": "krater.local/gpu",
		"devices": []any{map[string]any{"name": "job", "containerEdits": map[string]any{"deviceNodes": specs, "mounts": mounts}}},
	})
	return data, devices, err
}

// findLibraries picks the driver's 64-bit libraries out of what `ldconfig -p` prints, by the name programs ask for.
func findLibraries(cache, goarch string) map[string]string {
	want := map[string]string{"amd64": "x86-64", "arm64": "AArch64"}[goarch]
	out := map[string]string{}
	for _, line := range strings.Split(cache, "\n") {
		left, path, ok := strings.Cut(strings.TrimSpace(line), " => ")
		soname, kind, _ := strings.Cut(left, " ")
		if !ok || !strings.Contains(kind, want) || out[soname] != "" || !plainPath.MatchString(path) {
			continue
		}
		for _, lib := range driverLibraries {
			if soname == lib || (strings.HasSuffix(lib, ".") && strings.HasPrefix(soname, lib)) {
				out[soname] = path
			}
		}
	}
	return out
}
