package main

import (
	"context"
	"encoding/json"
	"encoding/xml"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"os/signal"
	"os/user"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// agentMain is `krater-runner agent`, the service on a partner's machine.
func agentMain(args []string) int {
	flags := flag.NewFlagSet("agent", flag.ContinueOnError)
	configPath := flags.String("config", "/etc/krater-agent/config.json", "the site's configuration")
	tokenPath := flags.String("token-file", "", "the site's token (default: the service's credential named token)")
	state := flags.String("state", "/var/lib/krater-agent", "the agent's folder")
	check := flags.Bool("check", false, "read the configuration, find the GPUs and the hosts, and end")
	keys := flags.Bool("keys", false, "print the public key of each place at the relay, for the relay's operator, and end")
	if flags.Parse(args) != nil {
		return SetupFailed
	}
	log.SetOutput(&scrubWriter{w: os.Stderr})
	fail := func(err error) int {
		logf("%v", err)
		return SetupFailed
	}
	config, err := readAgentConfig(*configPath)
	if err != nil {
		return fail(err)
	}
	if err := checkAccount(); err != nil {
		return fail(err)
	}
	exe, err := os.Executable()
	if err != nil {
		return fail(err)
	}
	host := &linuxHost{config: config, state: *state, exe: exe}
	if *keys {
		made, err := relayKeys(*state, len(config.Relay.Addresses))
		if err != nil {
			return fail(err)
		}
		for i, k := range made {
			fmt.Println(config.Relay.Addresses[i], k.Public)
		}
		return 0
	}
	if *check {
		gpus, cuda, err := host.GPUs()
		if err != nil {
			return fail(err)
		}
		for _, g := range gpus {
			fmt.Printf("%s, %d MB, %s\n", g.Name, g.MemoryMB, g.UUID)
		}
		l := host.Limits(1)
		fmt.Printf("CUDA %s; for jobs: %d MB of memory, %.1f CPUs\n", cuda, l.MemoryBytes>>20, l.CPUs)
		if ids := imageKeyIDs(config.ImageKeys); len(ids) > 0 {
			fmt.Printf("images need a signature of: %s\n", strings.Join(ids, ", "))
		} else {
			fmt.Println("images need no signature: there are no image_keys")
		}
		if err := findHosts(config); err != nil {
			return fail(err)
		}
		return 0
	}
	credential := *tokenPath == ""
	if credential {
		*tokenPath = filepath.Join(os.Getenv("CREDENTIALS_DIRECTORY"), "token")
	}
	token, err := readToken(*tokenPath, credential)
	if err != nil {
		return fail(err)
	}
	if host.service, err = delegatedCgroup(); err != nil {
		return fail(err)
	}
	agent := &Agent{Config: config, Token: token, State: *state, Host: host, loan: loan{path: lendAnswer},
		HTTP: &http.Client{Transport: storageClient().Transport}}
	if err := agent.Setup(); err != nil {
		return fail(err)
	}
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer cancel()
	logf("agent %s: %d kinds of GPU", agentVersion, len(agent.machines))
	agent.Run(ctx)
	agent.Shutdown()
	return 0
}

// rootGroups give their members root, or the files and devices of the whole machine. setup-machine.sh has the same list.
var rootGroups = []string{"sudo", "admin", "wheel", "adm", "root", "docker", "lxd", "incus", "libvirt", "kvm", "disk", "shadow",
	"systemd-journal"}

var ownStatus = "/proc/self/status" // tests change it

// checkAccount refuses an account that can become root: a job that got out of the sandbox would have all its rights. No
// setting skips it. In the service the agent doesn't see the machine's own list of groups, so the service also runs
// setup-machine.sh's check as root before each start. What counts here is what the kernel says about this process.
func checkAccount() error {
	status, err := os.ReadFile(ownStatus)
	if err != nil {
		return fmt.Errorf("%w: %w", errAccount, err)
	}
	var listed []string
	if u, err := user.LookupId(strconv.Itoa(os.Getuid())); err == nil {
		if listed, err = u.GroupIds(); err != nil {
			return fmt.Errorf("%w: %w", errAccount, err)
		}
	}
	return accountIsSafe(string(status), listed, func(gid string) string {
		if g, err := user.LookupGroupId(gid); err == nil {
			return g.Name
		}
		return ""
	})
}

// accountIsSafe reads /proc/self/status. `listed` are the groups that the account has in /etc/group.
func accountIsSafe(status string, listed []string, nameOf func(gid string) string) error {
	field := map[string][]string{}
	for _, line := range strings.Split(status, "\n") {
		key, values, _ := strings.Cut(line, ":")
		field[key] = strings.Fields(values)
	}
	_, hasGroups := field["Groups"]
	if len(field["Uid"]) != 4 || len(field["Gid"]) != 4 || !hasGroups {
		return fmt.Errorf("%w: the kernel doesn't say which account this is", errAccount)
	}
	if slices.Contains(field["Uid"], "0") {
		return fmt.Errorf("%w: it runs as root", errAccount)
	}
	own := field["Gid"][0]
	for _, gid := range slices.Concat(field["Gid"], field["Groups"], listed) {
		name := nameOf(gid)
		group := strings.TrimSpace(gid + " " + name)
		if gid == "0" || slices.Contains(rootGroups, name) {
			return fmt.Errorf("%w: it is in the group %s", errAccount, group)
		} else if gid != own {
			return fmt.Errorf("%w: it is in the group %s besides its own", errAccount, group)
		}
	}
	return nil
}

// findHosts looks up each host that the agent needs, with the machine's own name servers.
func findHosts(c *AgentConfig) error {
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	relay, _, _ := net.SplitHostPort(c.Relay.Endpoint)
	for field, host := range map[string]string{"krater_url": hostOf(c.KraterURL), "echo_url": hostOf(c.EchoURL), "relay.endpoint": relay} {
		if _, err := net.DefaultResolver.LookupHost(ctx, host); err != nil {
			return fmt.Errorf("the host in %s has no address here: %w", field, err)
		}
	}
	for _, each := range c.Relay.More { // jobs can do without
		host, _, _ := net.SplitHostPort(each)
		if _, err := net.DefaultResolver.LookupHost(ctx, host); err != nil {
			logf("a host in relay.more_endpoints has no address here: %v", err)
		}
	}
	return nil
}

func hostOf(address string) string {
	u, err := url.Parse(address)
	if err != nil {
		return ""
	}
	return u.Hostname()
}

// linuxHost is the real machine.
type linuxHost struct {
	config  *AgentConfig
	state   string
	exe     string
	service cgroup
}

func (h *linuxHost) Free(dir string) (int64, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, err
	}
	return int64(st.Bavail) * int64(st.Bsize), nil
}

func (h *linuxHost) Limits(share float64) Limits {
	kb, _ := keyedValue("/proc/meminfo", "MemTotal:")
	memory := float64(kb)*1024 - h.config.ReserveMemoryGB*(1<<30)
	cpus := float64(runtime.NumCPU()) - h.config.ReserveCPUs
	return Limits{MemoryBytes: int64(memory * share), CPUs: max(cpus*share, 0.5)}
}

// smiReport is what the agent reads of `nvidia-smi -q -x`.
type smiReport struct {
	CUDA string `xml:"cuda_version"`
	GPUs []struct {
		Name   string `xml:"product_name"`
		UUID   string `xml:"uuid"`
		Minor  string `xml:"minor_number"`
		Memory string `xml:"fb_memory_usage>total"`
	} `xml:"gpu"`
}

func (h *linuxHost) GPUs() ([]GPU, string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, nvidiaSMIPath, "-q", "-x")
	cmd.Env, cmd.WaitDelay = []string{}, time.Second
	out, err := cmd.Output()
	if err != nil {
		return nil, "", fmt.Errorf("nvidia-smi doesn't list this machine's GPUs: %w", err)
	}
	return parseSMI(out)
}

func parseSMI(data []byte) ([]GPU, string, error) {
	var r smiReport
	if err := xml.Unmarshal(data, &r); err != nil {
		return nil, "", fmt.Errorf("nvidia-smi's list can't be read: %w", err)
	}
	var out []GPU
	for _, g := range r.GPUs {
		minor, err := strconv.Atoi(strings.TrimSpace(g.Minor))
		memory, isMB := strings.CutSuffix(strings.TrimSpace(g.Memory), " MiB")
		mb, err2 := strconv.ParseInt(memory, 10, 64)
		if err != nil || err2 != nil || !isMB || !strings.HasPrefix(g.UUID, "GPU-") {
			return nil, "", errors.New("nvidia-smi describes a GPU in a way this agent doesn't know")
		}
		out = append(out, GPU{GPUDevice{UUID: g.UUID, Minor: minor}, g.Name, mb})
	}
	cuda := strings.TrimSpace(r.CUDA)
	if _, err := strconv.ParseFloat(cuda, 64); err != nil {
		cuda = ""
	}
	return out, cuda, nil
}

// InUse says if a person is logged in at the machine itself (logind gives such a session a seat). Remote sessions
// don't count, nor does the login screen.
func (h *linuxHost) Addresses() ([]localAddress, error) { return localAddresses("/sys/class/net") }

func (h *linuxHost) InUse() bool { return seated("/run/systemd/sessions") }

func seated(dir string) bool {
	files, _ := filepath.Glob(filepath.Join(dir, "*"))
	for _, path := range files {
		data, err := os.ReadFile(path)
		if err != nil {
			continue
		}
		session := map[string]string{}
		for _, line := range strings.Split(string(data), "\n") {
			key, value, _ := strings.Cut(line, "=")
			session[key] = value
		}
		if session["SEAT"] != "" && strings.HasPrefix(session["CLASS"], "user") && session["REMOTE"] != "1" && session["STATE"] != "closing" {
			return true
		}
	}
	return false
}

const (
	jobCgroupPrefix = "job-"
	proveCgroup     = "escape-test"
)

func (h *linuxHost) Leftovers() []string {
	var stuck []string
	if test := h.service.child(proveCgroup); test.kill(10*time.Second) == nil {
		test.remove()
	}
	dirs, _ := filepath.Glob(filepath.Join(string(h.service), jobCgroupPrefix+"*"))
	for _, dir := range dirs {
		c := cgroup(dir)
		if err := c.kill(10 * time.Second); err != nil {
			stuck = append(stuck, strings.TrimPrefix(filepath.Base(dir), jobCgroupPrefix))
			continue
		}
		c.remove()
	}
	return stuck
}

func (h *linuxHost) EndOld(id string) bool {
	c := h.service.child(jobCgroupPrefix + id)
	if _, err := os.Lstat(string(c)); errors.Is(err, os.ErrNotExist) {
		return true
	}
	if c.kill(10*time.Second) != nil {
		return false
	}
	c.remove()
	return true
}

func (h *linuxHost) Used(folders ...string) (int64, error) { return diskUse(folders...) }

func (h *linuxHost) Verify(ctx context.Context, image string) error {
	return verifyImage(ctx, apptainerPath, image, h.state, h.config.ImageKeys)
}

type hostProcess struct {
	cmd    *exec.Cmd
	cgroup cgroup
	log    string
}

func (h *linuxHost) Start(id, folder, runner string, spec JobSpec) (jobProcess, error) {
	return h.start(jobCgroupPrefix+id, folder, spec, exec.Command(runner, "sif-job", folder))
}

// start runs the program in a new cgroup of its own, from its first instruction.
func (h *linuxHost) start(name, folder string, spec JobSpec, cmd *exec.Cmd) (*hostProcess, error) {
	if err := checkAccount(); err != nil {
		return nil, err
	}
	job, err := newJobCgroup(h.service, name, spec.Limits)
	if err != nil {
		h.service.child(name).remove()
		return nil, err
	}
	spec.Cgroup = string(job)
	data, err := json.Marshal(spec)
	if err == nil {
		if err = writeFile(filepath.Join(folder, "job.json"), data); err != nil {
			err = fmt.Errorf("%w: %w", errNotReady, err)
		}
	}
	p := &hostProcess{cmd: cmd, cgroup: job, log: filepath.Join(folder, "runner.log")}
	var out *os.File
	if err == nil {
		out, err = os.OpenFile(p.log, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	}
	if err != nil {
		job.remove()
		return nil, err
	}
	defer out.Close()
	cmd.Env, cmd.Dir, cmd.Stdout, cmd.Stderr = []string{}, folder, out, out
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	dir, err := job.child("runner").into(cmd.SysProcAttr)
	if err == nil {
		err = cmd.Start()
		dir.Close()
	}
	if err != nil {
		job.remove()
		return nil, err
	}
	return p, nil
}

func (p *hostProcess) Wait() int { return exitCode(p.cmd.Wait()) }

func (p *hostProcess) Stop() { _ = p.cmd.Process.Signal(syscall.SIGTERM) }

func (p *hostProcess) Kill() error { return p.cgroup.kill(10 * time.Second) }

func (p *hostProcess) Clean() { p.cgroup.remove() }

// Tail is the end of what the runner said, for the machine's journal only.
func (p *hostProcess) Tail() string {
	f, err := os.Open(p.log)
	if err != nil {
		return ""
	}
	defer f.Close()
	if info, err := f.Stat(); err == nil {
		_, _ = f.Seek(max(info.Size()-4000, 0), io.SeekStart)
	}
	data, _ := io.ReadAll(io.LimitReader(f, 4000))
	return string(data)
}

func (h *linuxHost) Prove(ctx context.Context, folder string, spec JobSpec, shell bool) int {
	// A copy, because a job sees the path of its runner, and this program's own can be anywhere (neutral_linux.go).
	exe := filepath.Join(h.state, "runners", "agent")
	program, err := os.ReadFile(h.exe)
	if err == nil {
		_ = os.Remove(exe)
		err = errors.Join(writeFile(exe, program), os.Chmod(exe, 0o500))
	}
	if err != nil {
		logf("the escape test can't be prepared: %v", err)
		return ExitNotReady
	}
	args := []string{"sandbox-check", "--echo", h.config.EchoURL}
	if shell {
		args = append(args, "--shell")
	}
	p, err := h.start(proveCgroup, folder, spec, exec.Command(exe, append(args, folder)...))
	if err != nil {
		logf("the escape test can't be started: %v", err)
		if errors.Is(err, errNotReady) {
			return ExitNotReady
		}
		return ExitUnsafe
	}
	ended := make(chan int, 1)
	go func() { ended <- p.Wait() }()
	code := ExitUnsafe
	select {
	case code = <-ended:
	case <-ctx.Done():
		if code = ExitInterrupted; strings.Contains("\n"+p.Tail(), "\nFAIL ") {
			code = 1 // it had found something
		}
	}
	if err := p.Kill(); err != nil {
		logf("the escape test: %v", err)
		return ExitUnsafe
	}
	p.Clean()
	if code != 0 && ctx.Err() == nil {
		for _, line := range strings.Split(p.Tail(), "\n") {
			if line != "" && !strings.HasPrefix(line, "ok ") {
				logf("escape test: %s", line)
			}
		}
	}
	return code
}
