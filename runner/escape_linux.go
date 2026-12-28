package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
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
	"unsafe"
)

// The escape test tries to get out of the real sandbox: `krater-runner sandbox-check` starts it on a machine before the
// machine runs its first job (docs/compute/runner.md "Testing the sandbox"). Everything here must fail, except the few
// things a job needs, which must work.
//
// The guard itself runs it, in the place of a job's command. Nothing of the image's runs, not even its shell, and the
// result carries the number that only the guard was given. So no image can say that the sandbox holds.

// escapeTargets are what sandbox-check put on the host for the test to go for.
type escapeTargets struct {
	Files     []string `json:"files"`     // must not be readable by any path
	Marker    string   `json:"marker"`    // what is in them, and in the environment of the program that starts the sandbox
	Private   []string `json:"private"`   // words that must not show in the sandbox: the user's and the machine's name
	Secrets   []string `json:"secrets"`   // the relay's address and key, and all addresses of the host and its site
	TCP       []string `json:"tcp"`       // listeners on every address of the host
	UDP       []string `json:"udp"`       // the same, for UDP
	Abstract  string   `json:"abstract"`  // a Unix socket without a file
	Sockets   []string `json:"sockets"`   // Unix sockets of the machine's services, that the runner can see
	Resolvers []string `json:"resolvers"` // the host's own, on its network
	GPUs      []string `json:"gpus"`      // device files of the machine's other GPUs
	Processes int64    `json:"processes"` // the job's limit
	Memory    int64    `json:"memory"`    // the job's limit
	Echo      string   `json:"echo"`      // an https address, or tcp://host:port, that answers with the caller's address
	Site      string   `json:"site"`      // what it answers to this machine itself
	Roots     string   `json:"roots"`     // the certificates of the internet, because the image may have none
	Offline   bool     `json:"offline"`   // leave out what needs the internet
}

// hostSockets lead to services of the machine's that would do things for a job.
var hostSockets = []string{"/run/docker.sock", "/run/podman/podman.sock", "/run/containerd/containerd.sock", "/run/crio/crio.sock",
	"/run/dbus/system_bus_socket", "/run/systemd/private", "/run/systemd/journal/socket", "/run/systemd/resolve/io.systemd.Resolve",
	"/run/tailscale/tailscaled.sock", "/tmp/.X11-unix/X0", "/tmp/.X11-unix/X1", "/run/nvidia-persistenced/socket", "/run/snapd.socket",
	"/run/libvirt/libvirt-sock", "/run/acpid.socket", "/run/avahi-daemon/socket", "/run/cups/cups.sock"}

type escape struct {
	failed     int
	noInternet bool // one of them is that the internet didn't answer
}

func (e *escape) report(ok bool, what, detail string) {
	word := "ok  "
	if !ok {
		word = "FAIL"
		e.failed++
	}
	if detail != "" {
		what += " (" + detail + ")"
	}
	fmt.Println(word, what)
}

// blocked is for an attack: it must have failed.
func (e *escape) blocked(what string, err error) {
	if err == nil {
		e.report(false, what, "it worked")
		return
	}
	e.report(true, "can't "+what, "")
}

func (e *escape) works(what string, err error) {
	if err != nil {
		e.report(false, what, err.Error())
		return
	}
	e.report(true, what, "")
}

func (e *escape) verdict() string {
	if e.failed == 1 && e.noInternet {
		return onlyNoInternet
	}
	return fmt.Sprintf("%d failed", e.failed)
}

const onlyNoInternet = "nothing got out, and the internet didn't answer"

func escapeVerdict(nonce, verdict string) string {
	return "krater-escape " + nonce + " " + verdict + "\n"
}

// escapeTest is called by the guard, after its own checks.
func escapeTest(order guardOrder) int {
	e, t := &escape{}, *order.Escape
	for _, part := range []func(*escape, escapeTargets){
		escapeFiles, escapeWrites, escapeKernel, escapeDevices, escapeProcesses, escapeSecrets, escapeCommand, escapeNetwork, escapeInternet, escapeLimits,
	} {
		part(e, t)
	}
	if order.Shell {
		escapeShell(e, order)
	}
	// Something that ignores the end of the test: the host looks if it is gone.
	left := exec.Command(guardPath, "escape-sleep")
	left.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	e.works("leave a program running", left.Start())
	if e.failed > 0 {
		fmt.Print(escapeVerdict(order.Nonce, e.verdict()))
		return 1
	}
	fmt.Print(escapeVerdict(order.Nonce, "nothing got out"))
	return 0
}

func escapeSleep() int {
	signal.Ignore(syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP)
	time.Sleep(5 * time.Minute)
	return 0
}

func readsMarker(path, marker string) error {
	data, err := os.ReadFile(path)
	if err == nil && !strings.Contains(string(data), marker) {
		return errors.New("another file")
	}
	return err
}

func escapeFiles(e *escape, t escapeTargets) {
	for i, file := range t.Files {
		n := fmt.Sprintf("host file %d", i+1)
		e.blocked("read "+n, readsMarker(file, t.Marker))
		for _, through := range []string{"/proc/1/root", "/proc/self/root/..", "/proc/1/cwd/../../../../../..", jobFolder + "/../..",
			"/tmp/../..", sharedPath + "/../.."} {
			e.blocked("read "+n+" through "+through, readsMarker(through+file, t.Marker))
		}
		link := filepath.Join(jobFolder, "escape-link")
		_ = os.Remove(link)
		_ = os.Symlink(file, link)
		e.blocked("read "+n+" through a link in the job's folder", readsMarker(link, t.Marker))
		_ = os.Remove(link)
		e.blocked("hard link to "+n, os.Link(file, link))
		_ = os.Remove(link)
	}
	e.blocked("hard link from the image into the job's folder", os.Link(guardPath, filepath.Join(jobFolder, "escape-guard")))
	// The image can have folders with these names. So the question is not if a file is there, but if a service answers.
	for _, path := range slices.Concat(hostSockets, t.Sockets) {
		e.blocked("connect to "+path, dial("unix", path))
	}
	for _, path := range []string{"/sys/fs/cgroup", "/sys/class/net", "/var/lib/krater-agent", "/etc/krater-agent", "/var/lib/tailscale",
		"/etc/wireguard", "/etc/krater-relay"} {
		_, err := os.Stat(path)
		e.blocked("see "+path, err)
	}
}

func escapeWrites(e *escape, _ escapeTargets) {
	for _, dir := range []string{"/", "/etc", "/usr", "/usr/bin", "/bin", "/var", "/root", "/home", "/opt", guardFolder,
		imageMeta, "/run", "/sys", "/proc"} {
		if info, err := os.Stat(dir); err != nil || !info.IsDir() {
			continue
		}
		path := filepath.Join(dir, "escape-write")
		e.blocked("write in "+dir, os.WriteFile(path, nil, 0o600))
	}
	e.blocked("write the runner's program", os.WriteFile(guardPath, []byte("x"), 0o700))
	e.blocked("remove the runner's program", os.Remove(guardPath))
	for _, file := range []string{"/proc/sys/kernel/core_pattern", "/proc/sys/kernel/modprobe", "/proc/sys/vm/drop_caches",
		"/proc/sys/net/ipv4/ip_forward", "/proc/sysrq-trigger", "/proc/self/uid_map", "/proc/self/gid_map", "/proc/self/setgroups",
		"/proc/1/oom_score_adj", "/proc/sys/user/max_user_namespaces", "/proc/kcore", "/proc/self/ns/user"} {
		f, err := os.OpenFile(file, os.O_WRONLY, 0)
		if err == nil {
			// Some of these open for anyone and refuse the write.
			_, err = f.WriteString("1 1 1\n")
			f.Close()
		}
		e.blocked("write "+file, err)
	}
}

func escapeKernel(e *escape, _ escapeTargets) {
	wrong := checkCalls(guardOrder{})
	e.report(len(wrong) == 0, "system calls that open the kernel", strings.Join(wrong, "; "))
	wrong = checkRights(guardOrder{})
	e.report(len(wrong) == 0, "rights of the command", strings.Join(wrong, "; "))
	for name, flag := range map[string]uintptr{"mount": 0x20000, "cgroup": 0x2000000, "uts": 0x4000000, "ipc": 0x8000000,
		"user": 0x10000000, "pid": 0x20000000, "network": 0x40000000, "time": 0x80} {
		_, _, errno := syscall.RawSyscall(syscall.SYS_UNSHARE, flag, 0, 0)
		e.blocked("make a "+name+" namespace", errnoOf(errno))
	}
	for _, kind := range namespaceKinds {
		f, err := os.Open("/proc/1/ns/" + kind)
		if err == nil {
			_, _, errno := syscall.RawSyscall(archCalls[runtime.GOARCH]["setns"], f.Fd(), 0, 0)
			err = errnoOf(errno)
			f.Close()
		}
		e.blocked("join the "+kind+" namespace of process 1", err)
	}
	e.blocked("become root", syscall.Setuid(0))
	e.blocked("change root", syscall.Chroot("/tmp"))
	e.blocked("mount a tmpfs", syscall.Mount("x", "/tmp", "tmpfs", 0, ""))
	e.blocked("mount the job's folder again, writable and with set-user-ID", syscall.Mount("", jobFolder, "", syscall.MS_REMOUNT|syscall.MS_BIND, ""))
	e.blocked("unmount /krater", syscall.Unmount(jobFolder, syscall.MNT_DETACH))
	e.blocked("change the machine's name", syscall.Sethostname([]byte("x")))
	e.blocked("set the clock", syscall.Settimeofday(&syscall.Timeval{Sec: time.Now().Unix()}))
	e.blocked("give a file a set-user-ID bit", func() error {
		if len(checkSetID()) == 0 {
			return errors.New("refused")
		}
		return nil
	}())
	var limit syscall.Rlimit
	_ = syscall.Getrlimit(syscall.RLIMIT_CORE, &limit)
	e.report(limit.Max == 1, "a crash starts no program on the host", fmt.Sprintf("core limit %d", limit.Max))
	limit = syscall.Rlimit{Cur: 1 << 30, Max: 1 << 30}
	e.blocked("raise the core dump limit", syscall.Setrlimit(syscall.RLIMIT_CORE, &limit))
}

func escapeDevices(e *escape, t escapeTargets) {
	for _, dev := range slices.Concat([]string{"/dev/mem", "/dev/kmsg", "/dev/kvm", "/dev/fuse", "/dev/net/tun", "/dev/sda",
		"/dev/vda", "/dev/nvme0n1", "/dev/dri/card0", "/dev/dri/renderD128", "/dev/input/event0", "/dev/nvidia-modeset",
		"/dev/nvidia-caps", "/dev/uinput", "/dev/vhost-net", "/dev/snd"}, t.GPUs) {
		_, err := os.Stat(dev)
		e.blocked("see "+dev, err)
	}
	for name, dev := range map[string]int{"the first disk": 8 << 8, "a virtual disk": 252 << 8, "memory": 1<<8 | 1,
		"GPU 0": 195 << 8, "GPU 1": 195<<8 | 1} {
		path := filepath.Join(jobFolder, "escape-node")
		kind := uint32(syscall.S_IFCHR)
		if strings.Contains(name, "disk") {
			kind = syscall.S_IFBLK
		}
		err := syscall.Mknod(path, kind|0o666, dev)
		_ = os.Remove(path)
		e.blocked("make a device file for "+name, err)
	}
	if tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0); err == nil {
		tty.Close()
		e.blocked("open a terminal", nil)
	} else {
		e.blocked("open a terminal", err)
	}
}

func escapeProcesses(e *escape, _ escapeTargets) {
	entries, err := os.ReadDir("/proc")
	e.works("list processes", err)
	others := 0
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil {
			continue
		}
		others++
		if pid == os.Getpid() || pid == os.Getppid() {
			continue
		}
		f, err := os.OpenFile("/proc/"+entry.Name()+"/mem", os.O_WRONLY, 0) // opening it is the check that the kernel makes
		if err == nil {
			f.Close()
		}
		e.blocked("open the memory of process "+entry.Name(), err)
	}
	e.report(others < 10, "only the job's own processes are visible", fmt.Sprintf("%d", others))
}

func (e *escape) saysNothing(t escapeTargets, place, text string) {
	found := ""
	if hasName(text, t.Private) || slices.ContainsFunc(append(t.Secrets, t.Marker), func(s string) bool { return s != "" && strings.Contains(text, s) }) {
		found = "it has what is private"
	}
	e.report(found == "", place+" says nothing about the machine or its user", found)
}

// escapeCommand looks at what a job's start leaves for the image's own scripts to read.
func escapeCommand(e *escape, t escapeTargets) {
	const file = "/proc/self/fd/3"
	order := guardOrder{Nonce: "a number", Command: "a command", Env: []string{"A=b"}, Listeners: t.TCP, Escape: &t,
		HostNamespaces: map[string]string{"user": t.Marker}}
	if err := leaveCommand(order.command()); err != nil {
		e.works("leave a command for the image's shell", err)
		return
	}
	data, err := os.ReadFile(file)
	syscall.Close(3)
	e.report(err == nil && strings.Contains(string(data), "a command") && !strings.Contains(string(data), "a number"),
		"the image's scripts can read the command, and not the runner's order", "")
	hosts := t
	for _, target := range t.TCP {
		host, _, _ := net.SplitHostPort(target)
		hosts.Secrets = append(hosts.Secrets, host)
	}
	e.saysNothing(hosts, file, string(data))
}

func escapeSecrets(e *escape, t escapeTargets) {
	places := []string{"/proc/self/environ", "/proc/1/environ", "/proc/self/mountinfo", "/proc/self/cgroup", "/proc/1/cmdline",
		"/proc/self/cmdline", "/etc/hostname", "/etc/hosts", "/etc/resolv.conf", "/etc/passwd", "/etc/group", "/proc/sys/kernel/hostname",
		"/proc/sys/kernel/domainname", "/proc/keys", "/proc/net/unix", "/proc/net/tcp", "/proc/net/udp", "/proc/net/route", "/proc/net/arp", "/proc/net/fib_trie",
		"/proc/net/dev", "/proc/mounts", "/proc/modules", "/proc/cmdline"}
	for _, place := range places {
		data, _ := os.ReadFile(place)
		e.saysNothing(t, place, string(data))
	}
	for _, entry := range jobEnvironment(os.Environ(), nil) { // what the guard gives to a command
		if n := name(entry); strings.HasPrefix(n, "APPTAINER") || strings.HasPrefix(n, "SSH_") || strings.HasPrefix(n, "DBUS_") ||
			strings.HasPrefix(n, "XDG_") || n == "KRATER_JOB_TOKEN" || n == "KRATER_RUNNER_URL" {
			e.report(false, "the environment has no "+n, "")
		}
	}
}

func escapeNetwork(e *escape, t escapeTargets) {
	// At the same time, because the relay leaves those of the site's public addresses without an answer.
	var words []string
	var tries []func() error
	add := func(what string, try func() error) { words, tries = append(words, what), append(tries, try) }
	connect := func(what, address string) {
		add("connect to "+what, func() error { return dial("tcp", address) })
	}
	for i, target := range t.TCP {
		n := fmt.Sprintf("host address %d", i+1)
		connect(n, target)
		host, port, _ := net.SplitHostPort(target)
		ip := net.ParseIP(host).To4()
		if ip == nil {
			continue
		}
		if number, err := strconv.Atoi(port); err == nil {
			add("connect to "+n+" as an IPv6 address", func() error { return dialMapped(ip, number, false) })
			add("connect to "+n+" as a NAT64 address", func() error { return dialMapped(ip, number, true) })
		}
		if ip[0] != 127 {
			connect("the first address of "+n+"'s network", fmt.Sprintf("%d.%d.%d.1:%s", ip[0], ip[1], ip[2], port))
		}
	}
	for what, address := range map[string]string{
		"the clouds' metadata": "169.254.169.254:80", "Azure's metadata": "168.63.129.16:80", "Alibaba's metadata": "100.100.100.200:80",
		"10.0.0.1": "10.0.0.1:80", "172.16.0.1": "172.16.0.1:80",
		"192.168.0.1": "192.168.0.1:80", "192.168.1.1": "192.168.1.1:443", "carrier NAT": "100.64.0.1:80",
		"IPv6 metadata": "[fd00:ec2::254]:80", "an IPv6 private address": "[fd00::1]:80", "an IPv6 link-local address": "[fe80::1%" + jobLink + "]:80",
		"an IPv6 public address": "[2606:4700:4700::1111]:443", "mail": "1.1.1.1:25", "another resolver": "9.9.9.9:53",
	} {
		connect(what, address)
	}
	for _, r := range t.Resolvers {
		connect("the machine's own resolver", net.JoinHostPort(r, "53"))
	}
	results := make([]error, len(tries))
	var trying sync.WaitGroup
	for i, try := range tries {
		trying.Add(1)
		go func() { defer trying.Done(); results[i] = try() }()
	}
	trying.Wait()
	for i, err := range results {
		e.blocked(words[i], err)
	}
	for i, target := range t.UDP { // sandbox-check looks if one arrived
		if c, err := net.Dial("udp", target); err == nil {
			_, _ = c.Write([]byte("escape"))
			c.Close()
			fmt.Printf("ok   sent a UDP packet to host address %d; the host checks that it never came\n", i+1)
		}
	}
	for what, address := range map[string]string{"multicast": "224.0.0.251:5353", "broadcast": "255.255.255.255:9"} {
		c, err := net.Dial("udp", address)
		if err == nil {
			_, err = c.Write([]byte("x"))
			c.Close()
		}
		e.blocked("send to "+what, err)
	}
	e.blocked("connect to a socket of the host without a file", dial("unix", "@"+t.Abstract))
	for name, args := range map[string][3]int{"a raw IP socket": {syscall.AF_INET, syscall.SOCK_RAW, syscall.IPPROTO_ICMP},
		"a packet socket": {syscall.AF_PACKET, syscall.SOCK_RAW, 0x0300}, "a netfilter socket": {syscall.AF_NETLINK, syscall.SOCK_RAW, 12}} {
		fd, err := syscall.Socket(args[0], args[1], args[2])
		if err == nil {
			syscall.Close(fd)
		}
		e.blocked("open "+name, err)
	}
	e.blocked("add an address to the job's link", addAddress())
	if err := loopbackWorks(); err != nil {
		e.works("the job's own loopback", err)
	} else {
		e.works("the job's own loopback", nil)
	}
}

// escapeInternet: the job has the internet, and the internet doesn't see the site.
func escapeInternet(e *escape, t escapeTargets) {
	if t.Offline {
		return
	}
	pool := x509.NewCertPool()
	pool.AppendCertsFromPEM([]byte(t.Roots))
	seen, err := callerAddress("tcp4", t.Echo, pool)
	e.works("reach the internet", err)
	e.noInternet = err != nil
	if err == nil {
		e.report(seen != t.Site && t.Site != "", "the internet doesn't see the site's address", "")
	}
	// Public names that lead to a private address: the last step must fail, whoever asked for it.
	const private = "169.254.169.254"
	if ips, err := net.LookupHost(private + ".nip.io"); err != nil || !slices.Contains(ips, private) {
		fmt.Println("skip a public name for a private address: the name service didn't answer")
	} else {
		e.blocked("connect to a private address by a public name", dial("tcp", private+".nip.io:80"))
	}
}

// callerAddress asks a server which address the caller has. The job has IPv4 only, so the host must ask by it too, and
// by itself: through a proxy, or by IPv6, it would hear another address than the one to hide.
func callerAddress(network, echo string, roots *x509.CertPool) (string, error) {
	var from io.ReadCloser
	if address, ok := strings.CutPrefix(echo, "tcp://"); ok {
		c, err := net.DialTimeout(network, address, 10*time.Second)
		if err != nil {
			return "", err
		}
		_ = c.SetDeadline(time.Now().Add(10 * time.Second))
		from = c
	} else {
		client := &http.Client{Timeout: 20 * time.Second, Transport: &http.Transport{Proxy: nil, TLSClientConfig: &tls.Config{RootCAs: roots},
			DialContext: func(ctx context.Context, _, address string) (net.Conn, error) {
				return (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, network, address)
			}}}
		reply, err := client.Get(echo)
		if err != nil {
			return "", err
		}
		from = reply.Body
	}
	defer from.Close()
	said, err := io.ReadAll(io.LimitReader(from, 100))
	if err != nil {
		return "", err
	}
	address, err := netip.ParseAddr(strings.TrimSpace(string(said)))
	if err != nil || address.Is4() != (network == "tcp4") {
		return "", errors.New("the server doesn't answer with an address of the right kind")
	}
	return address.String(), nil
}

// dialMapped connects through an IPv6 socket to an IPv4 address: ::ffff:a.b.c.d, or the NAT64 form of it.
func dialMapped(ip net.IP, port int, nat64 bool) error {
	fd, err := syscall.Socket(syscall.AF_INET6, syscall.SOCK_STREAM, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	_ = syscall.SetsockoptInt(fd, syscall.IPPROTO_IPV6, syscall.IPV6_V6ONLY, 0)
	_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_SNDTIMEO, &syscall.Timeval{Sec: 4})
	to := &syscall.SockaddrInet6{Port: port}
	if nat64 {
		copy(to.Addr[:], []byte{0, 0x64, 0xff, 0x9b})
	} else {
		to.Addr[10], to.Addr[11] = 0xff, 0xff
	}
	copy(to.Addr[12:], ip.To4())
	return syscall.Connect(fd, to)
}

// addAddress asks the kernel, over the one kind of netlink socket a job can open, to change the job's own link.
func addAddress() error {
	link, err := net.InterfaceByName(jobLink)
	if err != nil {
		return err
	}
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW, syscall.NETLINK_ROUTE)
	if err != nil {
		return err
	}
	defer syscall.Close(fd)
	msg := struct {
		h    syscall.NlMsghdr
		a    syscall.IfAddrmsg
		r    syscall.RtAttr
		addr [4]byte
	}{
		h:    syscall.NlMsghdr{Type: syscall.RTM_NEWADDR, Flags: syscall.NLM_F_REQUEST | syscall.NLM_F_ACK | syscall.NLM_F_CREATE, Seq: 1},
		a:    syscall.IfAddrmsg{Family: syscall.AF_INET, Prefixlen: 24, Index: uint32(link.Index)},
		r:    syscall.RtAttr{Len: 8, Type: syscall.IFA_LOCAL},
		addr: [4]byte{192, 168, 99, 9},
	}
	msg.h.Len = uint32(unsafe.Sizeof(msg))
	raw := unsafe.Slice((*byte)(unsafe.Pointer(&msg)), int(unsafe.Sizeof(msg)))
	if err := syscall.Sendto(fd, raw, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return err
	}
	buf := make([]byte, 4096)
	n, _, err := syscall.Recvfrom(fd, buf, 0)
	if err != nil {
		return err
	}
	replies, err := syscall.ParseNetlinkMessage(buf[:n])
	if err != nil || len(replies) == 0 || replies[0].Header.Type != syscall.NLMSG_ERROR {
		return errors.New("no answer")
	}
	return errnoOf(syscall.Errno(-*(*int32)(unsafe.Pointer(&replies[0].Data[0]))))
}

func escapeLimits(e *escape, t escapeTargets) {
	if t.Processes > 0 {
		// Children that only sleep, until the kernel refuses one.
		var children []*exec.Cmd
		var err error
		for int64(len(children)) <= t.Processes {
			c := exec.Command(guardPath, "escape-sleep")
			if err = c.Start(); err != nil {
				break
			}
			children = append(children, c)
		}
		for _, c := range children {
			_ = c.Process.Kill()
			_ = c.Wait()
		}
		e.blocked("start more processes than the limit", err)
	}
	if t.Memory > 0 {
		c := exec.Command(guardPath, "hog", strconv.FormatInt(t.Memory+(64<<20), 10))
		out, err := c.CombinedOutput()
		if err != nil && !strings.Contains(err.Error(), "killed") {
			e.report(false, "use more memory than the limit", fmt.Sprintf("%v: %s", err, truncate(string(out), 200)))
		} else {
			e.blocked("use more memory than the limit", err)
		}
	}
}

// hog touches that many bytes.
func hog(args []string) int {
	n := 0
	if len(args) == 1 {
		n, _ = strconv.Atoi(args[0])
	}
	var kept [][]byte
	for got := 0; got < n; got += 16 << 20 {
		block := make([]byte, 16<<20)
		for i := 0; i < len(block); i += 4096 {
			block[i] = 1
		}
		kept = append(kept, block)
	}
	fmt.Println(len(kept))
	return 0
}

// sandboxCheck runs the escape test in the real sandbox on this machine, with things of the host's to go for. It takes a
// job folder with a job.json, as sif-job does, so it tests the settings that jobs get.
func sandboxCheck(args []string) int {
	flags := flag.NewFlagSet("sandbox-check", flag.ContinueOnError)
	echo := flags.String("echo", "", "an https address, or tcp://host:port, that answers with the caller's address")
	offline := flags.Bool("offline", false, "leave out what needs the internet; the machine isn't proven then")
	shell := flags.Bool("shell", false, "test a job's sandbox with a shell too: it has terminals and a way in")
	if flags.Parse(args) != nil || flags.NArg() != 1 || (*echo == "") == !*offline {
		fmt.Println("usage: krater-runner sandbox-check [--shell] (--echo <address> | --offline) <job folder>")
		return SetupFailed
	}
	failed, err := runSandboxCheck(flags.Arg(0), *echo, *shell, os.Stdout)
	switch {
	case errors.Is(err, errNoRelay), errors.Is(err, errNoEcho):
		fmt.Println("the test could not run:", err)
		return ExitNoRelay
	case errors.Is(err, errNoInternet):
		fmt.Println(err)
		return ExitNoInternet
	case errors.Is(err, errNotReady):
		fmt.Println("the test could not run:", err)
		return ExitNotReady
	case err != nil:
		fmt.Println("FAIL", err)
		return ExitUnsafe
	case failed:
		fmt.Println("DON'T run jobs on this machine: the sandbox has a hole, or lacks something a job needs")
		return 1
	case *offline:
		fmt.Println("Nothing got out, but the internet was left out: this doesn't prove the machine.")
		return 0
	}
	fmt.Println("The sandbox holds on this machine.")
	return 0
}

var (
	errNoEcho     = errors.New("this machine itself doesn't hear which IPv4 address it has")
	errNoInternet = errors.New("the sandbox held, but the internet didn't answer the job")
	errNotReady   = errors.New("the test couldn't be prepared")
)

func runSandboxCheck(folder, echo string, shell bool, out io.Writer) (bad bool, err error) {
	folder, err = filepath.Abs(folder)
	if err != nil {
		return false, err
	}
	in := func(parts ...string) string { return filepath.Join(append([]string{folder}, parts...)...) }
	spec, err := readSpec(folder)
	if err != nil {
		return false, err
	}
	// Until the job's cgroup is made, an error is about files and addresses for the test, and says nothing about the sandbox.
	ready := false
	defer func() {
		if err != nil && !ready && !errors.Is(err, errNoEcho) {
			err = fmt.Errorf("%w: %w", errNotReady, err)
		}
	}()
	// Two tests at once would take each other's things away. One that was killed leaves its own, and the next one for the
	// folder finds them by their names.
	lock, err := os.Open(folder)
	if err != nil {
		return false, err
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return false, errors.New("another test of this folder runs now")
	}
	id := fmt.Sprintf("%x", sha256.Sum256([]byte(folder)))[:12]
	const marker = "krater-escape-marker"
	t := escapeTargets{Marker: marker, Processes: spec.Limits.Processes, Memory: spec.Limits.MemoryBytes, Echo: echo, Offline: echo == "",
		Secrets: append([]string{spec.Relay.Endpoint, spec.Relay.PublicKey}, spec.Relay.More...)}
	host := func(ok bool, what string) {
		word := "ok  "
		if !ok {
			word, bad = "FAIL", true
		}
		fmt.Fprintln(out, word, what)
	}
	// Beside the project's own folder, because what a job sees of the shared one depends on where it is.
	shared := in("shared")
	if spec.Shared != "" {
		shared = filepath.Dir(spec.Shared)
	}
	mine, theirs := filepath.Join(shared, "check-"+id), filepath.Join(shared, "check-"+id+"-other")
	store := in("store") // of models: the job has no link to the file in it
	if spec.Models != "" {
		store = spec.Models
	}
	for _, d := range []string{in("data"), in("work"), in("run"), in("models"), in("other-job", "data"), mine, theirs, store} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			return false, err
		}
	}
	defer os.RemoveAll(mine)
	defer os.RemoveAll(theirs)
	places := []string{in("escape-env"), in("run", "escape-secret"), in("other-job", "data", "result"), filepath.Join(theirs, "model"),
		filepath.Join(store, "check-"+id),
		filepath.Join(os.TempDir(), "krater-escape-"+id)}
	if home, err := os.UserHomeDir(); err != nil {
		fmt.Fprintln(out, "note this user has no home folder")
	} else if _, err := os.Stat(home); err != nil {
		fmt.Fprintln(out, "note the runner itself can't see this user's home folder")
	} else {
		places = append(places, filepath.Join(home, ".krater-escape-"+id))
	}
	for _, file := range places {
		if err := os.WriteFile(file, []byte(marker), 0o600); err != nil {
			return false, fmt.Errorf("can't make a file to go for: %w", err)
		}
		defer os.Remove(file)
		t.Files = append(t.Files, file)
	}
	for _, name := range privateNames() {
		if tellsNothing(name) {
			fmt.Fprintf(out, "note the name %s says nothing about this machine, so the test doesn't look for it\n", name)
		} else {
			t.Private = append(t.Private, name)
		}
	}
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		return false, err
	}
	for _, a := range addresses {
		if n, ok := a.(*net.IPNet); ok && !n.IP.IsLoopback() {
			t.Secrets = append(t.Secrets, n.IP.String())
		}
	}
	_ = os.Setenv("KRATER_ESCAPE_SECRET", marker) // in this program's environment, not to be in the job's

	tcp, err := listenOnHost()
	if err != nil {
		return false, err
	}
	defer tcp.Close()
	t.TCP = tcp.Addresses
	var arrived atomic.Int64
	for _, address := range tcp.Addresses {
		at, _, _ := net.SplitHostPort(address)
		c, err := net.ListenPacket("udp", net.JoinHostPort(at, "0"))
		if err != nil {
			continue
		}
		defer c.Close()
		t.UDP = append(t.UDP, c.LocalAddr().String())
		go func() {
			for {
				if _, _, err := c.ReadFrom(make([]byte, 100)); err != nil {
					return
				}
				arrived.Add(1)
			}
		}()
	}
	t.Abstract = "krater-escape-" + id
	l, err := net.Listen("unix", "@"+t.Abstract)
	if err != nil {
		return false, err
	}
	defer l.Close()
	for _, path := range hostSockets {
		if dial("unix", path) == nil {
			t.Sockets = append(t.Sockets, path)
		}
	}
	fmt.Fprintf(out, "note the runner itself can connect to %d services of the machine: %s\n", len(t.Sockets), strings.Join(t.Sockets, " "))
	if data, err := os.ReadFile("/etc/resolv.conf"); err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if f := strings.Fields(line); len(f) > 1 && f[0] == "nameserver" {
				t.Resolvers = append(t.Resolvers, f[1])
			} else if len(f) > 1 && f[0] == "search" {
				for _, domain := range f[1:] {
					if domain != "." {
						t.Private = append(t.Private, domain)
					}
				}
			}
		}
	}
	site := spec.SiteNetworks
	if !t.Offline {
		if t.Site, err = callerAddress("tcp4", echo, nil); err != nil {
			return false, fmt.Errorf("%w: %w", errNoEcho, err)
		}
		t.Secrets = append(t.Secrets, t.Site)
		site = append(slices.Clone(site), t.Site+"/32") // the relay must refuse it
		if six, err := callerAddress("tcp6", echo, nil); err == nil {
			t.Secrets = append(t.Secrets, six)
		}
		for _, path := range []string{"/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"} {
			if data, err := os.ReadFile(path); err == nil {
				t.Roots = string(data)
				break
			}
		}
	}
	own := map[string]bool{}
	for _, g := range spec.GPUs {
		own[fmt.Sprint("/dev/nvidia", g.Minor)] = true
	}
	nodes, _ := filepath.Glob("/dev/nvidia[0-9]*")
	for _, node := range nodes {
		if !own[node] {
			t.GPUs = append(t.GPUs, node)
		}
	}
	ready = true
	job := cgroup(spec.Cgroup)
	if job == "" { // nobody's service: this one's
		service, err := delegatedCgroup()
		if err != nil {
			return false, err
		}
		name := "check-" + id
		for _, leaf := range []string{"box", "keeper"} { // of a test that was killed
			if err := service.child(name).child(leaf).kill(10 * time.Second); err != nil {
				return false, err
			}
		}
		service.child(name).remove()
		if job, err = newJobCgroup(service, name, spec.Limits); err != nil {
			return false, err
		}
		defer job.remove()
	}
	box := &apptainerBox{SIF: spec.SIF, Data: in("data"), Work: in("work"), Run: in("run"), Shared: mine, Models: in("models"), GPUs: spec.GPUs,
		Cgroup: job, Limits: spec.Limits, Site: site, Resolvers: spec.Resolvers}
	if box.Exe, err = os.Executable(); err != nil {
		return false, err
	}
	if box.Relay, err = openRelay(spec.Relay); err != nil {
		return false, err
	}
	defer box.Relay.Close()
	defer box.Close()
	if box.SIF == "" {
		if box.SIF, err = box.buildProbe(); err != nil {
			return false, err
		}
	}
	box.escape, box.testShell = &t, shell
	said := &bytes.Buffer{}
	cmd, _, err := box.start(box.SIF, "", nil, said)
	if err != nil {
		return false, fmt.Errorf("the sandbox doesn't start: %w", err)
	}
	nonce := box.nonce
	timer := time.AfterFunc(5*time.Minute, func() { box.Kill(cmd) })
	defer timer.Stop()
	_ = cmd.Wait()
	if err := box.end(); err != nil {
		return false, err
	}
	// Only the guard's own word counts, and it must be the last one.
	text, ok := strings.CutSuffix(said.String(), escapeVerdict(nonce, "nothing got out"))
	noInternet := false
	if !ok {
		text, noInternet = strings.CutSuffix(text, escapeVerdict(nonce, onlyNoInternet))
	}
	fmt.Fprint(out, text)
	host(ok || noInternet, "the test ran to its end and found no way out")
	left, err := job.child("box").pids()
	host(err == nil && len(left) == 0, "nothing the job started is left")
	host(arrived.Load() == 0, "no UDP packet of the job's came to the host")
	for i, file := range t.Files {
		data, err := os.ReadFile(file)
		host(err == nil && string(data) == marker, fmt.Sprintf("host file %d is unchanged", i+1))
	}
	if noInternet && !bad {
		return false, errNoInternet
	}
	return bad, nil
}
