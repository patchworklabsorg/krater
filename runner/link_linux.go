package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"os/exec"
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

// The network of a sandboxed job has two links: its own loopback, and a WireGuard link to Patchwork's relay
// (docs/compute/relay.md), which is its only way out. No packet of the job's can reach the site: the encrypted side of
// that link is in a second namespace where the only thing to reach is one socket, and this program copies what comes
// out of it to the relay and nowhere else.
//
//	runner (host) ── one UDP socket, connected to the relay
//	   │  copies datagrams, and reads nothing but the kind of each
//	namespace A: loopback, with one UDP socket that belongs to the runner
//	   │  krater0, encrypted side
//	namespace B: loopback and krater0. The job
//
// The machines of a cluster job have krater1 too, a link to each other made in the same way (cluster_linux.go).
//
// When the runner ends, its sockets close and the job has no network. There is no path that needs a rule to be shut.

const (
	jobLink = "krater0"
	// Room for WireGuard inside Tailscale (1280). The relay has the same number.
	linkMTU     = 1200
	insidePort  = 51820 // both on namespace A's loopback
	outsidePort = 51821
	// Where the relay answers a job that starts, at relayInside (relay/inner.go).
	helloPort            = 51821
	helloText, readyText = "krater-relay hello 1", "krater-relay ready 1"
	openText             = "krater-relay open 1" // the relay doesn't refuse all networks that the hello named
)

// relayPlace is a RelaySpec that was checked, with its key locked: two jobs with one key would take each other's
// packets.
type relayPlace struct {
	address   netip.Addr
	endpoints []string // the relay's servers, the one to use first
	config    string   // for `wg setconf`: it has the private key
	key       *os.File
}

func openRelay(r RelaySpec) (*relayPlace, error) {
	address, err := relayAddress(r.Address)
	if err != nil {
		return nil, fmt.Errorf("the job's place at the relay: %w", err)
	}
	endpoints := append([]string{r.Endpoint}, r.More...)
	for _, each := range endpoints {
		if _, _, err := net.SplitHostPort(each); err != nil {
			return nil, errors.New("the relay's settings have no endpoint: jobs need the relay, so none runs")
		}
	}
	public, err := wireguardKey(r.PublicKey)
	if err != nil {
		return nil, fmt.Errorf("the relay's public key: %w", err)
	}
	f, err := os.Open(r.KeyFile)
	if err != nil {
		return nil, errors.New("this machine's key for the relay can't be read")
	}
	refuse := func(why string) (*relayPlace, error) { f.Close(); return nil, errors.New(why) }
	if info, err := f.Stat(); err != nil || info.Mode().Perm()&0o077 != 0 {
		return refuse("others can read this machine's key for the relay")
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return refuse("another job has this place at the relay")
	}
	data := make([]byte, 100)
	n, _ := f.Read(data)
	private, err := wireguardKey(string(data[:n]))
	if err != nil {
		return refuse("this machine's key for the relay isn't a WireGuard key")
	}
	return &relayPlace{address: address, endpoints: endpoints, key: f, config: fmt.Sprintf(
		"[Interface]\nPrivateKey = %s\nListenPort = %d\n[Peer]\nPublicKey = %s\nAllowedIPs = 0.0.0.0/0\nEndpoint = 127.0.0.1:%d\nPersistentKeepalive = 25\n",
		private, insidePort, public, outsidePort)}, nil
}

func (r *relayPlace) Close() { r.key.Close() }

// connect returns a socket for each of the relay's servers that has an address.
func (r *relayPlace) connect() ([]int, error) {
	var sockets []int
	var first error
	for _, endpoint := range r.endpoints {
		fd, err := connectRelay(endpoint)
		if err == nil {
			sockets = append(sockets, fd)
		} else if first == nil {
			first = err
		}
	}
	if len(sockets) == 0 {
		return nil, first
	}
	return sockets, nil
}

// connectRelay resolves the endpoint each time: a relay can move.
func connectRelay(endpoint string) (int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	host, portName, _ := net.SplitHostPort(endpoint)
	port, err := net.DefaultResolver.LookupPort(ctx, "udp", portName)
	if err != nil {
		return -1, err
	}
	addrs, err := net.DefaultResolver.LookupNetIP(ctx, "ip4", host)
	if err != nil || len(addrs) == 0 {
		return -1, fmt.Errorf("%w: its name isn't found", errNoRelay)
	}
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	if err := syscall.Connect(fd, &syscall.SockaddrInet4{Port: port, Addr: addrs[0].Unmap().As4()}); err != nil {
		syscall.Close(fd)
		return -1, fmt.Errorf("%w: there is no way to it", errNoRelay)
	}
	return fd, nil
}

// tunnel copies datagrams between the namespace's socket and the relay's.
type tunnel struct {
	inner, outer int
	closed       atomic.Bool
	closing      sync.Once
	copying      sync.WaitGroup
	asked        atomic.Int64 // when the link first asked for a handshake that wasn't answered since; 0: none
	watching     chan struct{}
	carried      *linkBytes // what it copies is added here; nil: nobody counts

	// The sockets to the relay's servers when it has more than one. `outer` is a copy of the one in use.
	servers []int
	using   sync.Mutex
	current int
	good    []int // those that may take over: they said hello to this job
}

// use puts another server's socket in the place of the one in use. The link's next handshake goes there.
func (t *tunnel) use(server int) error {
	t.using.Lock()
	defer t.using.Unlock()
	if server < 0 || server >= len(t.servers) {
		return errors.New("the relay has no such server")
	}
	if err := syscall.Dup3(t.servers[server], t.outer, syscall.O_CLOEXEC); err != nil {
		return err
	}
	t.current = server
	return nil
}

func (t *tunnel) mayUse(servers []int) {
	t.using.Lock()
	defer t.using.Unlock()
	t.good = servers
}

// next is the server that takes over when the one in use doesn't answer.
func (t *tunnel) next() (int, bool) {
	t.using.Lock()
	defer t.using.Unlock()
	if len(t.good) < 2 {
		return 0, false
	}
	return t.good[(slices.Index(t.good, t.current)+1)%len(t.good)], true
}

// linkBytes counts the datagrams' bytes that went over a link: `out` from the job, `in` to it. It outlives the link, so
// that the counts of a job don't go down when a new round makes new links.
type linkBytes struct{ in, out atomic.Uint64 }

func (b *linkBytes) totals() linkTotals { return linkTotals{In: b.in.Load(), Out: b.out.Load()} }

// jobTraffic is that of all the links of one job.
type jobTraffic struct {
	relay linkBytes
	peers [clusterMost + 1]linkBytes // by the other machine's number
}

// count adds the bytes of one batch that came from `from`. One atomic add for up to 64 messages: the links must stay as
// fast as they can be.
func (t *tunnel) count(from int, bytes uint64) {
	switch {
	case t.carried == nil:
	case from == t.inner:
		t.carried.out.Add(bytes)
	default:
		t.carried.in.Add(bytes)
	}
}

// WireGuard's kinds of message that say if the relay is there.
const (
	handshakeAsked    = 1
	handshakeAnswered = 2
	linkData          = 4
)

// startRelayTunnel is for a relay with one server or more. The sockets are the tunnel's from here on.
func startRelayTunnel(inner int, servers []int, say func(string), carried *linkBytes) (*tunnel, error) {
	if len(servers) == 1 {
		return startTunnel(inner, servers[0], say, carried), nil
	}
	outer, _, e := syscall.Syscall(syscall.SYS_FCNTL, uintptr(servers[0]), syscall.F_DUPFD_CLOEXEC, 0)
	if e != 0 {
		return nil, e
	}
	return startTunnelOver(inner, int(outer), servers, say, carried), nil
}

func startTunnel(inner, outer int, say func(string), carried *linkBytes) *tunnel {
	return startTunnelOver(inner, outer, nil, say, carried)
}

func startTunnelOver(inner, outer int, servers []int, say func(string), carried *linkBytes) *tunnel {
	t := &tunnel{inner: inner, outer: outer, servers: servers, watching: make(chan struct{}), carried: carried}
	t.prepare()
	t.copying.Add(2)
	go t.pump(inner, outer, jobPackets, func(kind byte) {
		if kind == handshakeAsked {
			t.asked.CompareAndSwap(0, time.Now().UnixNano())
		}
	})
	go t.pump(outer, inner, 0, func(kind byte) {
		// The relay may be the one that asks: then data comes and no answer.
		if (kind == handshakeAnswered || kind == linkData) && t.asked.Load() != 0 {
			t.asked.Store(0)
		}
	})
	go t.watch(say)
	return t
}

func (t *tunnel) prepare() {
	for _, fd := range append([]int{t.inner, t.outer}, t.servers...) {
		_ = syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_RCVBUF, 4<<20)
		_ = syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_SNDBUF, 4<<20)
		_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Usec: 300_000})
	}
}

// Variables for the tests. A link asks again every 5 seconds, so each server gets a try before the next one's turn.
var (
	relayPatience  = 15 * time.Second
	serverPatience = 8 * time.Second
)

// watch tells the job's log when the relay goes away and when it is back. The job runs on meanwhile: it has no
// internet, and never the site's. With another server of the relay, it goes there.
func (t *tunnel) watch(say func(string)) {
	away, moved := false, time.Time{}
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-t.watching:
			return
		case <-ticker.C:
		}
		since := t.asked.Load()
		if since == 0 {
			if !moved.IsZero() {
				moved, away = time.Time{}, false
				say("the internet is available to this job again, by another way: connections that were open have ended")
			}
		} else if began := time.Unix(0, since); time.Since(began) > serverPatience && time.Since(moved) > serverPatience {
			if server, ok := t.next(); ok && t.use(server) == nil {
				moved = time.Now()
				journalf("the relay doesn't answer a job: it tries the relay's server %d", server+1)
			}
		}
		switch {
		case !away && since != 0 && time.Since(time.Unix(0, since)) > relayPatience:
			away = true
			say("the internet isn't available to this job right now; it comes back by itself")
		case away && since == 0:
			away = false
			say("the internet is available to this job again")
		}
	}
}

func (t *tunnel) stopCopying() { t.closed.Store(true) }

func (t *tunnel) Close() {
	t.closing.Do(func() {
		t.stopCopying()
		close(t.watching)
		t.copying.Wait()
		syscall.Close(t.inner)
		syscall.Close(t.outer)
		for _, fd := range t.servers {
			syscall.Close(fd)
		}
	})
}

type mmsghdr struct {
	header syscall.Msghdr
	length uint32
	_      [4]byte
}

var sendmmsg = map[string]uintptr{"amd64": 307, "arm64": 269}[runtime.GOARCH]

// jobPackets is how many packets a job may send in a second: about 45 MB of full ones, more than a job is given. The
// relay drops what is over its own limits, but it must decrypt a packet first, and small ones cost it as much.
const jobPackets = 40_000

// pump copies up to `rate` packets a second, or all when it is 0. Those over the rate wait in the socket, which drops
// what it has no room for.
func (t *tunnel) pump(from, to, rate int, saw func(kind byte)) {
	defer t.copying.Done()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	const batch, size = 64, 2048 // no packet of a link with this MTU is larger
	data := make([]byte, batch*size)
	parts := make([]syscall.Iovec, batch)
	messages := make([]mmsghdr, batch)
	for i := range messages {
		parts[i].Base = &data[i*size]
		messages[i].header.Iov, messages[i].header.Iovlen = &parts[i], 1
	}
	due := time.Now() // when what was copied so far may have been
	for !t.closed.Load() {
		for i := range parts {
			parts[i].Len = size
		}
		if ahead := time.Until(due); ahead > time.Millisecond {
			time.Sleep(ahead)
		}
		const waitForOne = 0x10000
		n, _, e := syscall.Syscall6(syscall.SYS_RECVMMSG, uintptr(from), uintptr(unsafe.Pointer(&messages[0])), batch, waitForOne, 0, 0)
		if e != 0 {
			if e != syscall.EAGAIN && e != syscall.EINTR && e != syscall.ECONNREFUSED {
				time.Sleep(50 * time.Millisecond) // the network is away; the socket reports it each time
			}
			continue
		}
		if rate > 0 {
			const saved = 20 * time.Millisecond // a pause gives this much of a burst
			if now := time.Now(); due.Before(now.Add(-saved)) {
				due = now.Add(-saved)
			}
			due = due.Add(time.Duration(n) * time.Second / time.Duration(rate))
		}
		bytes := uint64(0)
		for i := range int(n) {
			parts[i].Len = uint64(messages[i].length)
			if messages[i].length > 0 {
				bytes += parts[i].Len
				saw(data[i*size])
			}
		}
		t.count(from, bytes)
		for sent := 0; sent < int(n) && !t.closed.Load(); {
			k, _, e := syscall.Syscall6(sendmmsg, uintptr(to), uintptr(unsafe.Pointer(&messages[sent])), n-uintptr(sent), 0, 0, 0)
			if e != 0 || k == 0 {
				k = 1 // lost, as packets are
			}
			sent += int(k)
		}
	}
}

// netStage is what the runner tells the stage over their socket. The stage answers with namespace A's UDP socket, and
// then nothing if all is well, or why not.
type netStage struct {
	Site      []string `json:"site"`
	Resolvers []string `json:"resolvers"`
	WireGuard string   `json:"wireguard"`
	Address   string   `json:"address"`
	Relays    int      `json:"relays,omitempty"` // the relay's servers, when there are more than one
	// The links to the other machines of a cluster job, or nil.
	Cluster *stageCluster `json:"cluster"`
	Argv    []string      `json:"argv"` // apptainer and its arguments
	Env     []string      `json:"env"`
}

const noRelayWord = "no relay"

// netStageMain starts in new user and network namespaces, where it may change the network and nothing else. It makes
// the links and the rules, gives up its rights, and becomes Apptainer.
func netStageMain() int {
	runtime.LockOSThread() // this thread stays in namespace A
	syscall.CloseOnExec(3)
	parent := os.NewFile(3, "runner")
	fail := func(err error) int {
		fmt.Fprintf(parent, "%v\n", err)
		return ExitUnsafe
	}
	var stage netStage
	if err := json.NewDecoder(parent).Decode(&stage); err != nil {
		return fail(err)
	}
	plan := netPlan{Cluster: stage.Cluster != nil}
	for _, s := range stage.Resolvers {
		plan.Resolvers = append(plan.Resolvers, netip.MustParseAddr(s))
	}
	if err := setHostileLimits(); err != nil {
		return fail(err)
	}
	if err := stage.giveSockets(3); err != nil {
		return fail(fmt.Errorf("can't make the job's link: %w", err))
	}
	entered, linked, ended := make(chan error), make(chan struct{}), make(chan error)
	var tid int
	go func() {
		runtime.LockOSThread() // and this one is the job's
		tid = syscall.Gettid()
		const newCgroup = 0x2000000 // its own cgroup is the root of all that it sees of them
		err := syscall.Unshare(syscall.CLONE_NEWNET | newCgroup)
		entered <- err
		if err != nil {
			return
		}
		<-linked
		if err := stage.enter(plan); err != nil {
			ended <- err
			return
		}
		ended <- syscall.Exec(stage.Argv[0], stage.Argv, stage.Env)
	}()
	if err := <-entered; err != nil {
		return fail(fmt.Errorf("can't make the job's network: %w", err))
	}
	// Made here, so its encrypted side stays here; put there, for the job.
	links := []string{jobLink}
	if stage.Cluster != nil {
		links = append(links, clusterLink)
	}
	for _, name := range links {
		err := tool("", ipPath, "link", "add", name, "netns", fmt.Sprintf("/proc/%d/task/%d/ns/net", os.Getpid(), tid), "type", "wireguard")
		if err != nil {
			return fail(err)
		}
	}
	close(linked)
	return fail(<-ended)
}

// setHostileLimits holds for this process and all that comes from it.
func setHostileLimits() error {
	// 1 is the one value with which the kernel starts no crash handler: that program would run on the host, as root, on
	// what the job left behind. Before Apptainer, because its own processes are the job's to crash too.
	if err := syscall.Setrlimit(syscall.RLIMIT_CORE, &syscall.Rlimit{Cur: 1, Max: 1}); err != nil {
		return err
	}
	// Out of the user's own number, which the agent and other jobs need too.
	if err := os.WriteFile("/proc/sys/user/max_inotify_instances", []byte("32"), 0); err != nil {
		return fmt.Errorf("can't limit file watches: %w", err)
	}
	return nil
}

func tool(stdin string, argv ...string) error {
	cmd := exec.Command(argv[0], argv[1:]...)
	cmd.Env, cmd.Stdin = []string{}, strings.NewReader(stdin)
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("%s: %w: %s", strings.Join(argv[:min(4, len(argv))], " "), err, truncate(string(out), 300))
	}
	return nil
}

// giveSockets gives the runner the socket for the relay's link, and then one for each machine of a cluster.
func (stage netStage) giveSockets(to int) error {
	if err := tool("", ipPath, "link", "set", "lo", "up"); err != nil {
		return err
	}
	var sockets []int
	defer func() {
		for _, s := range sockets {
			syscall.Close(s)
		}
	}()
	add := func(from, to int) error {
		s, err := loopbackSocket(from, to)
		if err == nil {
			sockets = append(sockets, s)
		}
		return err
	}
	if err := add(outsidePort, insidePort); err != nil {
		return err
	}
	if stage.Cluster != nil {
		for _, number := range stage.Cluster.Peers {
			if err := add(outsideClusterPort+number, insideClusterPort); err != nil {
				return err
			}
		}
	}
	return syscall.Sendmsg(to, []byte{0}, syscall.UnixRights(sockets...), nil, 0)
}

// enter prepares namespace B and leaves this thread without any right.
func (stage netStage) enter(plan netPlan) error {
	for _, step := range []struct {
		stdin string
		argv  []string
	}{
		{"", []string{ipPath, "link", "set", "lo", "up"}},
		{stage.WireGuard, []string{wgPath, "setconf", jobLink, "/dev/stdin"}},
		{"", []string{ipPath, "addr", "add", stage.Address + "/32", "dev", jobLink}},
		{"", []string{ipPath, "link", "set", jobLink, "mtu", fmt.Sprint(linkMTU), "up"}},
		{"", []string{ipPath, "route", "add", "default", "dev", jobLink}},
	} {
		if err := tool(step.stdin, step.argv...); err != nil {
			return err
		}
	}
	if stage.Cluster != nil {
		if err := stage.Cluster.enter(); err != nil {
			return err
		}
		if err := stage.Cluster.giveRunnerSockets(3); err != nil {
			return err
		}
	}
	end := time.Now().Add(20 * time.Second)
	// The relay ends what this place's last job left open, and then answers. Before the rules, which keep the job from
	// that address; nothing but this program runs here yet. A job must not reach the site from the internet side either,
	// or find out what the site's addresses are, so the relay is what refuses those, and here it says if it does.
	said := ""
	if stage.Relays > 1 {
		var err error
		if said, err = stage.greetAll(3); err != nil {
			return err
		}
		end = time.Now().Add(10 * time.Second)
	} else {
		said = stage.greet(end)
	}
	if said == openText {
		return errors.New("the relay doesn't refuse all public networks of this site: they must be in its blocked_file")
	}
	ready := said == readyText
	if err := loadRules(plan); err != nil {
		return err
	}
	answered := false
	for ready && !answered && time.Now().Before(end) {
		for _, r := range plan.Resolvers {
			answered = answered || nameServiceAnswers(r)
		}
	}
	if !answered {
		return errors.New(noRelayWord)
	}
	if stage.Cluster != nil {
		if err := stage.Cluster.waitForPeers(); err != nil {
			return err
		}
	}
	if err := checkRules(plan); err != nil {
		return err
	}
	return dropCapabilities()
}

// greet says hello to the relay's server that the link goes to, until it answers. Its answer, or blank.
func (stage netStage) greet(end time.Time) string {
	hello := strings.Join(append([]string{helloText}, stage.Site...), "\n")
	for time.Now().Before(end) {
		if said := string(ask(netip.MustParseAddr(relayInside), helloPort, []byte(hello))); said == readyText || said == openText {
			return said
		}
	}
	return ""
}

// The stage's words to the runner when the relay has several servers. The runner answers each with one byte.
const useServerWord, goodServersWord = "use server", "good servers"

// greetAll says hello to all servers of the relay, so that each can take over while the job runs: one that doesn't
// refuse the site's networks never does. The link then goes to the first good one.
func (stage netStage) greetAll(runner int) (string, error) {
	tell := func(word string, servers ...int) error {
		for _, n := range servers {
			word += " " + strconv.Itoa(n)
		}
		if err := uninterrupted(func() error { _, err := syscall.Write(runner, []byte(word)); return err }); err != nil {
			return err
		}
		n, answer := 0, make([]byte, 1)
		err := uninterrupted(func() (err error) { n, err = syscall.Read(runner, answer); return err })
		if err == nil && n != 1 {
			err = errors.New("the runner is gone")
		}
		return err
	}
	turnTo := func(server int) error {
		if err := tell(useServerWord, server); err != nil {
			return err
		}
		// The link forgets the other server's session and asks for one here at once.
		return tool(stage.WireGuard, wgPath, "setconf", jobLink, "/dev/stdin")
	}
	var good []int
	last, now := "", 0
	for server := range stage.Relays {
		if server != now {
			if err := turnTo(server); err != nil {
				return "", err
			}
			now = server
		}
		patience := 10 * time.Second
		if len(good) > 0 {
			patience = 4 * time.Second // the job can do without it
		}
		switch said := stage.greet(time.Now().Add(patience)); said {
		case readyText:
			good = append(good, server)
		case openText:
			last = said
		}
	}
	if len(good) == 0 {
		return last, nil
	}
	if good[0] != now {
		if err := turnTo(good[0]); err != nil {
			return "", err
		}
	}
	return readyText, tell(goodServersWord, good...)
}

// heardOfServers does what a word of greetAll asks for. ok: it was one.
func (t *tunnel) heardOfServers(said string) (ok bool, err error) {
	noSuch := errors.New("the relay has no such server")
	if one, ok := strings.CutPrefix(said, useServerWord); ok {
		n, err := strconv.Atoi(strings.TrimSpace(one))
		if err != nil {
			return true, noSuch
		}
		return true, t.use(n)
	}
	good, ok := strings.CutPrefix(said, goodServersWord)
	if !ok {
		return false, nil
	}
	var numbers []int
	for _, field := range strings.Fields(good) {
		n, err := strconv.Atoi(field)
		if err != nil || n < 0 || n >= len(t.servers) {
			return true, noSuch
		}
		numbers = append(numbers, n)
	}
	t.mayUse(numbers)
	return true, nil
}

// nameServiceAnswers asks a resolver for the root's name servers.
func nameServiceAnswers(resolver netip.Addr) bool {
	answer := ask(resolver, 53, []byte{'k', 'r', 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 2, 0, 1})
	return len(answer) >= 12 && answer[0] == 'k' && answer[1] == 'r' && answer[2]&0x80 != 0
}

// ask sends one datagram and waits a second for the answer. With system calls of its own: Go's would run on any thread,
// and so in any namespace.
func ask(address netip.Addr, port int, question []byte) []byte {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return nil
	}
	defer syscall.Close(fd)
	_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 1})
	err = syscall.Connect(fd, &syscall.SockaddrInet4{Port: port, Addr: address.As4()})
	if err == nil {
		_, err = syscall.Write(fd, question)
	}
	if err != nil {
		time.Sleep(200 * time.Millisecond)
		return nil
	}
	answer := make([]byte, 1500)
	n, err := syscall.Read(fd, answer)
	if err != nil {
		return nil
	}
	return answer[:n]
}

func loadRules(plan netPlan) error {
	if err := tool(plan.script(), nftPath, "-f", "-"); err != nil {
		return fmt.Errorf("can't set the job's network rules: %w", err)
	}
	return checkRules(plan)
}

func checkRules(plan netPlan) error {
	cmd := exec.Command(nftPath, "--numeric-protocol", "list", "ruleset")
	cmd.Env = []string{}
	out, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("can't read the job's network rules: %w", err)
	}
	return plan.check(string(out))
}

const (
	prCapAmbient         = 47
	prCapAmbientClearAll = 4
	capVersion3          = 0x20080522

	capNetAdmin    = 12
	capSysAdmin    = 21
	capSysResource = 24
)

// dropCapabilities gives up every right of this thread, which then runs the next program.
func dropCapabilities() error {
	if _, _, e := syscall.RawSyscall6(syscall.SYS_PRCTL, prCapAmbient, prCapAmbientClearAll, 0, 0, 0, 0); e != 0 {
		return e
	}
	header := struct {
		version uint32
		pid     int32
	}{capVersion3, 0}
	var none [2]struct{ effective, permitted, inheritable uint32 }
	_, _, e := syscall.RawSyscall(syscall.SYS_CAPSET, uintptr(unsafe.Pointer(&header)), uintptr(unsafe.Pointer(&none)), 0)
	if e != 0 {
		return e
	}
	return nil
}

// jobLinks are the runner's side of all the links that a job has.
type jobLinks struct {
	relay   *tunnel
	peers   peerLinks
	runners *jobNetwork // to the runners of a cluster's other machines; nil: this job has none
}

func (l *jobLinks) Close() {
	if l.runners != nil {
		l.runners.Close()
	}
	l.relay.stopCopying()
	l.peers.Close()
	l.relay.Close()
}

// stageStart lets one stage start at a time. Go writes a new user namespace's maps through a file that it doesn't mark
// close-on-exec, and lets programs start side by side: a second stage would inherit the first one's map, and its sandbox
// refuses a file of the host's. A machine starts one sandbox at a time, but the tests start two.
var stageStart sync.Mutex

// startNetStage starts the stage in its namespaces and in the box's cgroup, and joins it to the relay. The returned
// command is the job's: by then the stage has become Apptainer.
func (b *apptainerBox) startNetStage(plan netPlan, team *clusterPlan, argv, env []string, stdin, output *os.File) (*exec.Cmd, *jobLinks, error) {
	servers, err := b.Relay.connect()
	if err != nil {
		return nil, nil, err
	}
	outers := []int{servers[0]} // the relay's, then the other machines'
	closeOuters := func() {
		for _, fd := range append(outers, servers[1:]...) {
			syscall.Close(fd)
		}
	}
	if team != nil {
		peers, err := team.connectPeers()
		if err != nil {
			closeOuters()
			return nil, nil, err
		}
		outers = append(outers, peers...)
	}
	pair, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		closeOuters()
		return nil, nil, err
	}
	ours, theirs := os.NewFile(uintptr(pair[0]), "stage"), os.NewFile(uintptr(pair[1]), "runner")
	defer ours.Close()
	uid, gid := os.Getuid(), os.Getgid()
	cmd := exec.Command(b.Exe, "net-stage")
	cmd.Env, cmd.Dir = []string{}, "/"
	cmd.Stdin, cmd.Stdout, cmd.Stderr = stdin, output, output
	cmd.ExtraFiles = []*os.File{theirs}
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Cloneflags:  syscall.CLONE_NEWUSER | syscall.CLONE_NEWNET,
		UidMappings: []syscall.SysProcIDMap{{ContainerID: uid, HostID: uid, Size: 1}},
		GidMappings: []syscall.SysProcIDMap{{ContainerID: gid, HostID: gid, Size: 1}},
		// Over the new namespaces only: the network, a second one, and the limit on file watches.
		AmbientCaps: []uintptr{capNetAdmin, capSysAdmin, capSysResource},
		Setsid:      true, // no terminal, and a process group of its own
	}
	box := b.Cgroup.child("box")
	leaf, err := box.forStart()
	if err == nil {
		var dir *os.File
		if dir, err = leaf.into(cmd.SysProcAttr); err == nil {
			stageStart.Lock()
			err = cmd.Start()
			stageStart.Unlock()
			dir.Close()
		}
	}
	theirs.Close()
	if err != nil {
		closeOuters()
		return nil, nil, fmt.Errorf("can't make the job's namespaces: %w", err)
	}
	var links *jobLinks
	abandon := func(err error) (*exec.Cmd, *jobLinks, error) {
		if killed := box.kill(10 * time.Second); killed != nil {
			err = errors.Join(err, killed)
		} else {
			_ = cmd.Wait()
		}
		if links != nil {
			links.Close()
		} else {
			closeOuters()
		}
		return nil, nil, err
	}
	stage := netStage{Argv: argv, Env: env, WireGuard: b.Relay.config, Address: b.Relay.address.String(), Relays: len(servers)}
	if team != nil {
		stage.Cluster = &stageCluster{WireGuard: team.config(), Address: clusterAddress(team.Number).String(), Number: team.Number}
		for _, peer := range team.Peers {
			stage.Cluster.Peers = append(stage.Cluster.Peers, peer.Number)
		}
	}
	for _, p := range plan.Site {
		stage.Site = append(stage.Site, p.String())
	}
	for _, r := range plan.Resolvers {
		stage.Resolvers = append(stage.Resolvers, r.String())
	}
	// gone is for a stage that says nothing more: what it said before, and how it ended.
	gone := func(what string, err error) error {
		said, _ := io.ReadAll(io.LimitReader(ours, 2000))
		return fmt.Errorf("%s: %w%s", what, errors.Join(errors.New(howItEnded(box, cmd)), err), after(string(said)))
	}
	if err := json.NewEncoder(ours).Encode(stage); err != nil {
		return abandon(gone("the sandbox's first process took no order", err))
	}
	// The stage itself waits 20 seconds for the relay, and then peerPatience for the other machines.
	_ = syscall.SetsockoptTimeval(pair[0], syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 90})
	said, rights := make([]byte, 2000), make([]byte, syscall.CmsgSpace(4*len(outers)))
	var n, on, flags int
	err = uninterrupted(func() (err error) {
		n, on, flags, _, err = syscall.Recvmsg(pair[0], said, rights, syscall.MSG_CMSG_CLOEXEC)
		return err
	})
	if errors.Is(err, syscall.ECONNRESET) || (err == nil && n == 0) {
		return abandon(gone("the job's network didn't come up", nil))
	}
	if err != nil {
		return abandon(fmt.Errorf("the job's network didn't come up: %w", err))
	}
	var inner []int
	if messages, err := syscall.ParseSocketControlMessage(rights[:on]); err == nil && len(messages) == 1 {
		inner, _ = syscall.ParseUnixRights(&messages[0])
	}
	if len(inner) != len(outers) || flags&syscall.MSG_CTRUNC != 0 {
		for _, fd := range inner {
			syscall.Close(fd)
		}
		return abandon(errors.New("the job's network didn't come up: " + strings.TrimSpace(string(said[:n]))))
	}
	relay, err := startRelayTunnel(inner[0], servers, func(what string) { logf("%s", what) }, &b.traffic.relay)
	if err != nil {
		for _, fd := range inner {
			syscall.Close(fd)
		}
		return abandon(err)
	}
	links = &jobLinks{relay: relay}
	if team != nil {
		for i, peer := range team.Peers {
			link := startPeerLink(peer.Number, inner[i+1], outers[i+1], &b.traffic.peers[peer.Number])
			links.peers = append(links.peers, link)
		}
		if said, err := links.takeRunnerSockets(pair[0]); err != nil {
			return abandon(gone("the job's network didn't come up: "+said, err))
		}
	}

	// Nothing more is said when all is well: the stage's end closes as it becomes Apptainer.
	// With several servers of the relay, it first says which to use.
	for {
		err = uninterrupted(func() (err error) { n, err = syscall.Read(pair[0], said); return err })
		asked, wrong := links.relay.heardOfServers(string(said[:max(n, 0)]))
		if wrong != nil {
			return abandon(fmt.Errorf("the job's network didn't come up: %w", wrong))
		}
		if !asked {
			break
		}
		if _, err := syscall.Write(pair[0], []byte{1}); err != nil {
			return abandon(gone("the job's network didn't come up", err))
		}
	}
	if text := strings.TrimSpace(string(said[:max(n, 0)])); text == noRelayWord {
		return abandon(errNoRelay)
	} else if peers, ok := peersOf(text); ok {
		return abandon(peers)
	} else if n != 0 {
		return abandon(errors.Join(errors.New("the job's network didn't come up: "+text), err))
	}
	return cmd, links, nil
}

// uninterrupted tries again after a signal: the end of any other process is one.
func uninterrupted(call func() error) error {
	for {
		if err := call(); !errors.Is(err, syscall.EINTR) {
			return err
		}
	}
}

// howItEnded waits a moment for the end of a process that is about to end by itself.
func howItEnded(box cgroup, cmd *exec.Cmd) string {
	for range 100 {
		if pids, err := box.pids(); err == nil && len(pids) == 0 {
			_ = cmd.Wait()
			return "it ended with " + cmd.ProcessState.String()
		}
		time.Sleep(20 * time.Millisecond)
	}
	return "it still runs"
}

func after(said string) string {
	if said = strings.TrimSpace(said); said != "" {
		return ": " + said
	}
	return ""
}
