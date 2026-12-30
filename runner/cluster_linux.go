package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"
)

// The links between a cluster's machines (docs/compute/clusters.md "The network"). They are made as the one to the relay
// is (link_linux.go): the job sees krater1, a WireGuard link with a peer for each other machine. Its encrypted side is in
// namespace A, where the only things to reach are one socket for each peer, and the runner copies what comes out of each
// to that machine and nowhere else. A job can send to the other machines' jobs, and to nothing on the machines.

// The machines are in one network, so there is no other tunnel around this one: 1500 less what WireGuard adds.
const clusterMTU = 1420

const noPeersWord = "no peers"

// stageCluster is the part of a netStage that is for a cluster.
type stageCluster struct {
	WireGuard string `json:"wireguard"`
	Address   string `json:"address"`
	Number    int    `json:"number"`
	Peers     []int  `json:"peers"` // in the order in which their sockets are given
}

func (b *apptainerBox) Join(plan *clusterPlan) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.team = plan
}

// Linked sets what is done at each start when the links are up and before the command runs. Its context ends when the
// job is stopped.
func (b *apptainerBox) Linked(do func(context.Context, peerNetwork) error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.linked = do
}

// meet does it. The links count as up meanwhile, so that Krater hears when another machine goes away.
func (b *apptainerBox) meet(links *jobLinks) error {
	b.mu.Lock()
	do := b.linked
	if do == nil || links.runners == nil {
		b.mu.Unlock()
		return nil
	}
	b.peers = links.peers
	ctx, cancel := context.WithCancel(context.Background())
	b.cancel = cancel
	if b.aborted {
		cancel()
	}
	b.mu.Unlock()
	defer cancel()
	return do(ctx, links.runners)
}

func (b *apptainerBox) Silent() ([]int, bool) {
	b.mu.Lock()
	links := b.peers
	b.mu.Unlock()
	return links.silent()
}

func (b *apptainerBox) Addresses() ([]localAddress, error) { return localAddresses("/sys/class/net") }

func (b *apptainerBox) Carried() map[int]linkTotals {
	b.mu.Lock()
	defer b.mu.Unlock()
	out := map[int]linkTotals{}
	for _, p := range b.peers {
		out[p.number] = b.traffic.peers[p.number].totals()
	}
	return out
}

// netTotals are the bytes that the job received and sent over all its links, in all rounds: the relay's, which is its
// way to the internet, and the other machines' (Metrics.Net).
func (b *apptainerBox) netTotals() (in, out uint64, ok bool) {
	all := b.traffic.relay.totals()
	for i := range b.traffic.peers {
		t := b.traffic.peers[i].totals()
		all.In, all.Out = all.In+t.In, all.Out+t.Out
	}
	return all.In, all.Out, true
}

// notAMachines are ranges that no machine has on a network card for others to reach: "this network", carriers' and VPNs'
// addresses, those for protocols, examples and benchmarks, and reserved ones. Krater refuses them too.
var notAMachines = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"), netip.MustParsePrefix("100.64.0.0/10"), netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"), netip.MustParsePrefix("198.51.100.0/24"), netip.MustParsePrefix("203.0.113.0/24"),
	netip.MustParsePrefix("240.0.0.0/4"), jobRange,
}

// forPeers says if the cluster's other machines may be told of an address. Public ones too: at some sites the machines
// have no others. Krater uses them only between two machines of one network that share no private one.
func forPeers(addr netip.Addr) bool {
	return addr.Is4() && addr.IsGlobalUnicast() &&
		!slices.ContainsFunc(notAMachines, func(p netip.Prefix) bool { return p.Contains(addr) })
}

// localAddresses are the machine's own IPv4 addresses on its network cards: private ones before public ones, and then
// the fastest first. Not those of virtual links such as a container bridge or a VPN: they have the same address on every
// machine, or lead elsewhere.
func localAddresses(sys string) ([]localAddress, error) {
	links, err := net.Interfaces()
	if err != nil {
		return nil, errors.New("this machine's network can't be read")
	}
	var cards, others []localAddress
	for _, l := range links {
		if l.Flags&net.FlagUp == 0 || l.Flags&(net.FlagLoopback|net.FlagPointToPoint) != 0 {
			continue
		}
		addrs, err := l.Addrs()
		if err != nil {
			continue
		}
		for _, a := range addrs {
			n, ok := a.(*net.IPNet)
			if !ok {
				continue
			}
			addr, _ := netip.AddrFromSlice(n.IP)
			if addr = addr.Unmap(); !forPeers(addr) {
				continue
			}
			bits, _ := n.Mask.Size()
			found := localAddress{Address: addr.String(), Prefix: bits}
			if mbps, card := cardSpeed(sys, l.Name, 4); card {
				found.Mbps = mbps
				cards = append(cards, found)
			} else if !virtualLink(l.Name) {
				others = append(others, found)
			}
		}
	}
	if len(cards) == 0 {
		cards = others // in a virtual machine or a container a card can look like none
	}
	slices.SortStableFunc(cards, byUse)
	return cards[:min(len(cards), 8)], nil
}

func byUse(a, b localAddress) int {
	one, two := netip.MustParseAddr(a.Address).IsPrivate(), netip.MustParseAddr(b.Address).IsPrivate()
	switch {
	case one && !two:
		return -1
	case two && !one:
		return 1
	}
	return b.Mbps - a.Mbps
}

// cardSpeed says if a link is a network card, or a bridge, bond or VLAN over one, and how fast that is.
func cardSpeed(sys, name string, depth int) (mbps int, card bool) {
	dir := filepath.Join(sys, name)
	if _, err := os.Stat(filepath.Join(dir, "device")); err == nil {
		data, _ := os.ReadFile(filepath.Join(dir, "speed"))
		mbps, _ = strconv.Atoi(strings.TrimSpace(string(data)))
		return max(mbps, 0), true
	}
	below, _ := filepath.Glob(filepath.Join(dir, "lower_*"))
	for _, path := range below {
		if depth == 0 {
			break
		}
		if speed, ok := cardSpeed(sys, strings.TrimPrefix(filepath.Base(path), "lower_"), depth-1); ok {
			mbps, card = max(mbps, speed), true
		}
	}
	return mbps, card
}

func virtualLink(name string) bool {
	return slices.ContainsFunc([]string{"docker", "br-", "veth", "virbr", "lxc", "cni", "flannel", "tailscale", "zt", "wg"},
		func(prefix string) bool { return strings.HasPrefix(name, prefix) })
}

// peerLink copies datagrams between one peer's socket in the namespace and that machine's.
type peerLink struct {
	number int
	*tunnel
	last atomic.Int64 // when something came from there that only a peer with the right key sends
}

type peerLinks []*peerLink

// silent are the machines that nothing came from for a while.
func (l peerLinks) silent() ([]int, bool) {
	var out []int
	for _, p := range l {
		if time.Since(time.Unix(0, p.last.Load())) > clusterSilence {
			out = append(out, p.number)
		}
	}
	return out, len(l) > 0
}

func (l peerLinks) Close() {
	for _, p := range l { // all at once: each waits for its copying to end
		p.stopCopying()
	}
	for _, p := range l {
		p.Close()
	}
}

const transportData = 4 // WireGuard's kind of message for packets and keepalives

func startPeerLink(number, inner, outer int, carried *linkBytes) *peerLink {
	p := &peerLink{number: number, tunnel: &tunnel{inner: inner, outer: outer, watching: make(chan struct{}), carried: carried}}
	p.last.Store(time.Now().UnixNano())
	p.prepare()
	p.copying.Add(2)
	// No limit: what a cluster's machines send each other is what they are for.
	go p.pumpMany(inner, outer, func(byte) {})
	go p.pumpMany(outer, inner, func(kind byte) {
		if kind == transportData || kind == handshakeAnswered {
			p.last.Store(time.Now().UnixNano())
		}
	})
	return p
}

// The kernel takes and gives a row of packets of one size as one, with that size beside it. That is several times as fast
// as one by one, which would hold back machines with fast cards.
const (
	solUDP     = 17
	udpSegment = 103 // on what is sent
	udpGRO     = 104 // on what is received

	rowBytes   = 65000 // the kernel's most is 64 packets in 64 KB
	rowPackets = 64
)

// row is a message of one or more packets, all of `size` but the last, which can be smaller.
type row struct {
	parts   []syscall.Iovec
	bytes   int
	size    int
	control [24]byte // room for one number: a header of 16 and 8 for the value
}

// message writes the row's header for the kernel.
func (r *row) message(h *syscall.Msghdr) {
	*h = syscall.Msghdr{Iov: &r.parts[0]}
	h.Iovlen = uint64(len(r.parts))
	if r.bytes > r.size {
		c := (*syscall.Cmsghdr)(unsafe.Pointer(&r.control[0]))
		c.Level, c.Type, c.Len = solUDP, udpSegment, uint64(syscall.CmsgLen(2))
		*(*uint16)(unsafe.Pointer(&r.control[syscall.CmsgLen(0)])) = uint16(r.size)
		h.Control, h.Controllen = &r.control[0], uint64(syscall.CmsgSpace(2))
	}
}

// packetSize is how large the packets of a received row are, or its whole length for a single one.
func packetSize(h *syscall.Msghdr, control []byte, length int) int {
	if h.Controllen >= uint64(syscall.CmsgLen(4)) {
		c := (*syscall.Cmsghdr)(unsafe.Pointer(&control[0]))
		if c.Level == solUDP && c.Type == udpGRO {
			if size := int(*(*int32)(unsafe.Pointer(&control[syscall.CmsgLen(0)]))); size > 0 && size < length {
				return size
			}
		}
	}
	return length
}

// pumpMany copies like pump, without a limit, and in rows.
func (t *tunnel) pumpMany(from, to int, saw func(kind byte)) {
	defer t.copying.Done()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	const batch, room = 64, 1 << 16
	_ = syscall.SetsockoptInt(from, solUDP, udpGRO, 1) // an old kernel gives them one by one
	data, control := make([]byte, batch*room), make([]byte, batch*32)
	parts, messages := make([]syscall.Iovec, batch), make([]mmsghdr, batch)
	rows, out := make([]row, batch), make([]mmsghdr, batch)
	inRows := true
	for !t.closed.Load() {
		for i := range messages {
			parts[i] = syscall.Iovec{Base: &data[i*room], Len: room}
			messages[i].header = syscall.Msghdr{Iov: &parts[i], Iovlen: 1, Control: &control[i*32], Controllen: 32}
		}
		const waitForOne = 0x10000
		got, _, e := syscall.Syscall6(syscall.SYS_RECVMMSG, uintptr(from), uintptr(unsafe.Pointer(&messages[0])), batch, waitForOne, 0, 0)
		if e != 0 {
			if e != syscall.EAGAIN && e != syscall.EINTR && e != syscall.ECONNREFUSED {
				time.Sleep(50 * time.Millisecond)
			}
			continue
		}
		n, bytes := 0, uint64(0) // rows to send, and what is in them
		for i := range int(got) {
			length := int(messages[i].length)
			if length == 0 {
				continue
			}
			bytes += uint64(length)
			saw(data[i*room])
			size := packetSize(&messages[i].header, control[i*32:(i+1)*32], length)
			part := syscall.Iovec{Base: &data[i*room], Len: uint64(length)}
			if last := n - 1; last >= 0 && rows[last].takes(size, length) {
				rows[last].parts, rows[last].bytes = append(rows[last].parts, part), rows[last].bytes+length
				continue
			}
			rows[n].parts, rows[n].bytes, rows[n].size = append(rows[n].parts[:0], part), length, size
			n++
		}
		t.count(from, bytes)
		if inRows {
			for i := range n {
				rows[i].message(&out[i].header)
			}
			for sent := 0; sent < n && !t.closed.Load(); {
				k, _, e := syscall.Syscall6(sendmmsg, uintptr(to), uintptr(unsafe.Pointer(&out[sent])), uintptr(n-sent), 0, 0, 0)
				if e == syscall.EIO || e == syscall.EINVAL || e == syscall.EOPNOTSUPP {
					inRows = false // this kernel or card can't
					break
				}
				if e != 0 || k == 0 {
					k = 1 // lost, as packets are
				}
				sent += int(k)
			}
		}
		if !inRows {
			for i := range n {
				rows[i].oneByOne(to)
			}
		}
	}
}

// takes says if packets of `size`, `length` bytes in all, can go at the end of the row.
func (r *row) takes(size, length int) bool {
	return r.bytes%r.size == 0 && (size == r.size || (length == size && size < r.size)) &&
		r.bytes+length <= rowBytes && (r.bytes+length+r.size-1)/r.size <= rowPackets
}

func (r *row) oneByOne(to int) {
	for _, part := range r.parts {
		data := unsafe.Slice(part.Base, part.Len)
		for len(data) > 0 {
			packet := data[:min(r.size, len(data))]
			_, _ = syscall.Write(to, packet)
			data = data[len(packet):]
		}
	}
}

// connectPeers opens this machine's socket for each peer, in the plan's order. Each is bound to one address and
// connected to one other, so that it takes nothing from anywhere else. Its error is an errPeers: a card that is away, or
// has another address now, is no fault of the sandbox, and Krater hears which links are missing.
func (p *clusterPlan) connectPeers() ([]int, error) {
	var out []int
	var away errPeers
	end := time.Now().Add(10 * time.Second)
	for _, peer := range p.Peers {
		fd, err := p.connectPeer(peer, end)
		if err != nil {
			journalf("the link to machine %d: %v", peer.Number, err)
			away.Numbers = append(away.Numbers, peer.Number)
			continue
		}
		out = append(out, fd)
	}
	if len(away.Numbers) > 0 {
		closeAll(out)
		return nil, away
	}
	return out, nil
}

func (p *clusterPlan) connectPeer(peer clusterPeer, end time.Time) (int, error) {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	at := &syscall.SockaddrInet4{Port: hostClusterPort + peer.Number, Addr: netip.MustParseAddr(peer.Local).As4()}
	for ; ; time.Sleep(200 * time.Millisecond) {
		if err = syscall.Bind(fd, at); !errors.Is(err, syscall.EADDRINUSE) || time.Now().After(end) {
			break // in use: by the last round's, for a moment
		}
	}
	if err != nil {
		syscall.Close(fd)
		return -1, fmt.Errorf("can't open port %d: %w", at.Port, err)
	}
	to := &syscall.SockaddrInet4{Port: hostClusterPort + p.Number, Addr: netip.MustParseAddr(peer.Remote).As4()}
	if err := syscall.Connect(fd, to); err != nil {
		syscall.Close(fd)
		return -1, fmt.Errorf("there is no way to it: %w", err)
	}
	return fd, nil
}

// --- in the stage ---

// loopbackSocket is a UDP socket between two ports of the namespace's loopback.
func loopbackSocket(from, to int) (int, error) {
	s, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return -1, err
	}
	loopback := [4]byte{127, 0, 0, 1}
	if err = syscall.Bind(s, &syscall.SockaddrInet4{Port: from, Addr: loopback}); err == nil {
		err = syscall.Connect(s, &syscall.SockaddrInet4{Port: to, Addr: loopback})
	}
	if err != nil {
		syscall.Close(s)
		return -1, err
	}
	return s, nil
}

// enter brings krater1 up in the job's namespace.
func (c *stageCluster) enter() error {
	for _, step := range []struct {
		stdin string
		argv  []string
	}{
		{c.WireGuard, []string{wgPath, "setconf", clusterLink, "/dev/stdin"}},
		{"", []string{ipPath, "addr", "add", fmt.Sprintf("%s/%d", c.Address, clusterRange.Bits()), "dev", clusterLink}},
		{"", []string{ipPath, "link", "set", clusterLink, "mtu", strconv.Itoa(clusterMTU), "up"}},
	} {
		if err := tool(step.stdin, step.argv...); err != nil {
			return err
		}
	}
	return nil
}

// giveRunnerSockets gives the runner its own sockets in the job's network, now that krater1 has its address.
func (c *stageCluster) giveRunnerSockets(to int) error {
	sockets, err := runnerSocketsInside(c.Number)
	if err != nil {
		return fmt.Errorf("can't open the runners' port: %w", err)
	}
	defer closeAll(sockets)
	return syscall.Sendmsg(to, []byte{0}, syscall.UnixRights(sockets...), nil, 0)
}

// takeRunnerSockets is the other end. `said` is what the stage says instead, when something is wrong.
func (l *jobLinks) takeRunnerSockets(from int) (said string, err error) {
	data, rights := make([]byte, 2000), make([]byte, syscall.CmsgSpace(4*(1+runnerSockets+1)))
	var n, on int
	err = uninterrupted(func() (err error) {
		n, on, _, _, err = syscall.Recvmsg(from, data, rights, syscall.MSG_CMSG_CLOEXEC)
		return err
	})
	if err != nil {
		return "", err
	}
	var fds []int
	if messages, err := syscall.ParseSocketControlMessage(rights[:on]); err == nil && len(messages) == 1 {
		fds, _ = syscall.ParseUnixRights(&messages[0])
	}
	if len(fds) == 0 {
		return strings.TrimSpace(string(data[:n])), errors.New("it gave no sockets")
	}
	var others []int
	for _, p := range l.peers {
		others = append(others, p.number)
	}
	l.runners, err = newJobNetwork(fds, others)
	return "", err
}

var peerPatience = 40 * time.Second // the machines start within seconds of each other

// waitForPeers returns when there was a handshake with every machine: the command would find out later, and with an
// error that names no machine.
func (c *stageCluster) waitForPeers() error {
	for end := time.Now().Add(peerPatience); ; time.Sleep(300 * time.Millisecond) {
		cmd := exec.Command(wgPath, "show", clusterLink, "latest-handshakes")
		cmd.Env = []string{}
		out, err := cmd.Output()
		if err != nil {
			return fmt.Errorf("can't read the cluster's links: %w", err)
		}
		missing := c.without(string(out))
		if len(missing) == 0 {
			return nil
		}
		if time.Now().After(end) {
			return errors.New(noPeersWord + " " + strings.Join(missing, " "))
		}
	}
}

// without reads `wg show latest-handshakes`: a key and a time in a line, in the order of the configuration.
func (c *stageCluster) without(shown string) []string {
	since := map[string]string{}
	for _, line := range strings.Split(shown, "\n") {
		if f := strings.Fields(line); len(f) == 2 {
			since[f[0]] = f[1]
		}
	}
	var keys, missing []string
	for _, line := range strings.Split(c.WireGuard, "\n") {
		if key, ok := strings.CutPrefix(line, "PublicKey = "); ok {
			keys = append(keys, key)
		}
	}
	for i, key := range keys {
		if at := since[key]; at == "" || at == "0" {
			missing = append(missing, strconv.Itoa(c.Peers[i]))
		}
	}
	return missing
}

// peersOf reads the stage's last word.
func peersOf(text string) (errPeers, bool) {
	rest, ok := strings.CutPrefix(text, noPeersWord+" ")
	var e errPeers
	for _, word := range strings.Fields(rest) {
		if n, err := strconv.Atoi(word); err == nil {
			e.Numbers = append(e.Numbers, n)
		}
	}
	return e, ok && len(e.Numbers) > 0
}
