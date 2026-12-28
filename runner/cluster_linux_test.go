package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

func TestOnlyCardsAreAWayToOtherMachines(t *testing.T) {
	sys := t.TempDir()
	make := func(path, content string) {
		must(t, os.MkdirAll(filepath.Dir(filepath.Join(sys, path)), 0o755))
		must(t, os.WriteFile(filepath.Join(sys, path), []byte(content), 0o644))
	}
	make("eth0/device/x", "")
	make("eth0/speed", "10000\n")
	make("eth1/device/x", "")
	make("eth1/speed", "-1\n")
	make("bond0/lower_eth0/x", "")
	make("vlan7/lower_bond0/x", "")
	make("docker0/lower_veth1/x", "")
	make("veth1/x", "")
	for name, want := range map[string]struct {
		mbps int
		card bool
	}{"eth0": {10000, true}, "eth1": {0, true}, "bond0": {10000, true}, "vlan7": {10000, true}, "docker0": {0, false}, "none": {0, false}} {
		if mbps, card := cardSpeed(sys, name, 4); mbps != want.mbps || card != want.card {
			t.Errorf("%s: %d, %v", name, mbps, card)
		}
	}
	addresses, err := localAddresses("/sys/class/net")
	if err != nil {
		t.Fatal(err)
	}
	for _, a := range addresses {
		if strings.HasPrefix(a.Address, "127.") || a.Prefix == 0 {
			t.Errorf("%+v is no address in a network", a)
		}
	}
}

func TestTheMachinesWithoutAHandshakeAreNamed(t *testing.T) {
	p := aPlan(4)
	c := &stageCluster{WireGuard: p.config(), Peers: []int{2, 3, 4}}
	shown := p.Peers[0].PublicKey + "\t1766480000\n" + p.Peers[1].PublicKey + "\t0\n"
	if got := c.without(shown); !slices.Equal(got, []string{"3", "4"}) {
		t.Errorf("without a handshake: %v", got)
	}
	if e, ok := peersOf(noPeersWord + " 3 4"); !ok || e.Error() != "no answer from machine 3, 4" {
		t.Errorf("read as %v, %v", e, ok)
	}
	if _, ok := peersOf(noRelayWord); ok {
		t.Error("another word was read as machines")
	}
}

// The machine lost its address, for example with its cable: the others are missing then, and the sandbox has no fault.
func TestALinkWithoutThisMachinesAddressIsOneThatIsMissing(t *testing.T) {
	p := aPlan(3)
	for i := range p.Peers {
		p.Peers[i].Local = "192.0.2.1"
	}
	if fds, err := p.connectPeers(); fds != nil || !reflect.DeepEqual(err, errPeers{[]int{2, 3}}) {
		t.Errorf("%v, %v", fds, err)
	}
	p.Peers[0].Local, p.Peers[0].Remote = "127.0.0.1", "127.0.0.2" // one that works, whose socket must be closed again
	for range 2 {
		if _, err := p.connectPeers(); !reflect.DeepEqual(err, errPeers{[]int{3}}) {
			t.Errorf("%v", err)
		}
	}
}

// socketPair is two loopback sockets that send to each other.
func socketPair(t *testing.T, a, b int) (int, int) {
	t.Helper()
	x, err := loopbackSocket(a, b)
	must(t, err)
	y, err := loopbackSocket(b, a)
	must(t, err)
	return x, y
}

func TestPacketsArriveAsTheyWereSent(t *testing.T) {
	source, in := socketPair(t, 23101, 23102)
	between, across := socketPair(t, 23103, 23104)
	out, sink := socketPair(t, 23105, 23106)
	var counts [2]linkBytes
	first, second := startPeerLink(1, in, between, &counts[0]), startPeerLink(2, across, out, &counts[1])
	defer peerLinks{first, second}.Close()
	defer syscall.Close(source)
	defer syscall.Close(sink)
	_ = syscall.SetsockoptTimeval(sink, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 5})
	if silent, up := (peerLinks{first}).silent(); !up || len(silent) != 0 {
		t.Errorf("a new link is silent: %v, %v", silent, up)
	}
	// Rows of one size with a smaller end, single ones, and sizes that change with each.
	sizes := []int{1452, 1452, 1452, 700, 1452, 32, 32, 32, 148, 92, 1452, 1452, 1, 1452, 1452, 1452, 1452}
	received := make([]byte, 1<<16)
	for round := range 40 {
		for i, size := range sizes {
			packet := make([]byte, size)
			for at := range packet {
				packet[at] = byte(round + i*7 + at)
			}
			packet[0] = transportData
			if err := uninterrupted(func() (err error) { _, err = syscall.Write(source, packet); return err }); err != nil {
				t.Fatal(err)
			}
		}
		for i, size := range sizes {
			n := 0 // a signal ends a read with a timeout: read again then
			err := uninterrupted(func() (err error) { n, err = syscall.Read(sink, received); return err })
			if err != nil || n != size {
				t.Fatalf("round %d, packet %d has %d bytes, not %d: %v", round, i, n, size, err)
			}
			for at := 1; at < n; at++ {
				if received[at] != byte(round+i*7+at) {
					t.Fatalf("round %d, packet %d is another one at byte %d", round, i, at)
				}
			}
		}
	}
	// Every byte once: both links took it from their own namespace's side, which is out.
	want := linkTotals{}
	for _, size := range sizes {
		want.Out += 40 * uint64(size)
	}
	for i := range counts {
		if got := counts[i].totals(); got != want {
			t.Errorf("link %d counted %+v, not %+v", i+1, got, want)
		}
	}
	second.last.Store(1)
	if silent, _ := (peerLinks{second}).silent(); !slices.Equal(silent, []int{2}) {
		t.Errorf("silent: %v", silent)
	}
}

// A job's totals are of the relay's link and the others together, and a new round's links go on from them.
func TestAJobsNetworkIsCountedAndDoesntGoDownWithNewLinks(t *testing.T) {
	box := &apptainerBox{}
	// sockets are a link's two and the far end of each.
	sockets := func() (inner, outer, job, far int) {
		ends := [2][2]int{}
		for i := range ends {
			pair, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
			must(t, err)
			ends[i] = pair
		}
		return ends[0][0], ends[1][0], ends[0][1], ends[1][1]
	}
	move := func(from, to, size int) {
		t.Helper()
		_ = syscall.SetsockoptTimeval(to, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 5})
		must(t, uninterrupted(func() (err error) { _, err = syscall.Write(from, make([]byte, size)); return err }))
		// With a receive timeout, a socket's read ends with EINTR at any signal, also the runtime's own: then it reads again.
		n := 0
		if err := uninterrupted(func() (err error) { n, err = syscall.Read(to, make([]byte, 2000)); return err }); err != nil || n != size {
			t.Fatalf("%d bytes arrived of %d: %v", n, size, err)
		}
	}
	totals := func(in, out uint64) {
		t.Helper()
		eventually(t, fmt.Sprintf("%d in and %d out", in, out), func() bool {
			gotIn, gotOut, ok := box.netTotals()
			return ok && gotIn == in && gotOut == out
		})
	}
	totals(0, 0)
	for round := range uint64(2) {
		inner, outer, job, relay := sockets()
		tunnel := startTunnel(inner, outer, func(string) {}, &box.traffic.relay)
		move(job, relay, 100)
		move(relay, job, 30)
		inner, outer, peerJob, peer := sockets()
		link := startPeerLink(2, inner, outer, &box.traffic.peers[2])
		move(peerJob, peer, 1000)
		move(peer, peerJob, 500)
		totals(round*530+530, round*1100+1100)
		box.peers = peerLinks{link}
		if got := box.Carried()[2]; got != (linkTotals{In: (round + 1) * 500, Out: (round + 1) * 1000}) {
			t.Errorf("machine 2 in round %d: %+v", round+1, got)
		}
		box.peers = nil
		tunnel.Close()
		link.Close()
		for _, fd := range []int{job, relay, peerJob, peer} {
			syscall.Close(fd)
		}
		totals(round*530+530, round*1100+1100) // the links are gone, and what they carried stays
	}
}

// The same through the sandbox: what one machine's job sends the other is counted on both.
func TestSandboxTheBytesOfAClustersLinksAreCounted(t *testing.T) {
	boxes := linkedBoxes(t)
	const size = 20 << 20
	got := make(chan int64, 1)
	boxes[0].Linked(func(_ context.Context, network peerNetwork) error {
		go func() {
			c, err := network.Accept()
			if err != nil {
				got <- 0
				return
			}
			defer c.Close()
			n, _ := io.CopyN(io.Discard, c, size)
			_, _ = c.Write([]byte("k"))
			got <- n
		}()
		return nil
	})
	boxes[1].Linked(func(ctx context.Context, network peerNetwork) error {
		c, err := network.Dial(ctx, 1)
		if err != nil {
			return err
		}
		defer c.Close()
		if _, err = c.Write(make([]byte, size)); err != nil {
			return err
		}
		// As every request does: the socket is used again, and closing it drops what isn't there yet.
		_, err = io.ReadFull(c, make([]byte, 1))
		return err
	})
	var all sync.WaitGroup
	for _, box := range boxes {
		all.Add(1)
		go func() {
			defer all.Done()
			cmd, err := startLinked(box, "sleep 100", io.Discard)
			if err != nil {
				t.Error(err)
				return
			}
			t.Cleanup(func() { box.Kill(cmd) })
		}()
	}
	all.Wait()
	if t.Failed() {
		return
	}
	select {
	case n := <-got:
		if n != size {
			t.Fatalf("%d bytes arrived", n)
		}
	case <-time.After(30 * time.Second):
		t.Fatal("nothing arrived")
	}
	sent, received := boxes[1].Carried()[1], boxes[0].Carried()[2]
	if sent.Out < size || received.In < size || sent.Out > 2*size || received.In > 2*size {
		t.Errorf("sent %+v, received %+v, of %d", sent, received, size)
	}
	if in, _, _ := boxes[0].netTotals(); in < received.In {
		t.Errorf("the job's total %d is less than the link's %d", in, received.In)
	}
	boxes[0].Kill(nil)
	if in, _, _ := boxes[0].netTotals(); in < received.In {
		t.Errorf("the total went down to %d", in)
	}
}

// clusterJobs are two sandboxes on this machine, as the two machines of a cluster: each with a place at the relay, and an
// address of the machine's for the other.
func clusterJobs(t *testing.T) (*fakeCluster, []*hostJob) {
	t.Helper()
	c := newFakeCluster(2)
	c.address = "127.0.1."
	jobs := []*hostJob{newHostJob(t, c.machine(t, 1)), newHostJob(t, c.machine(t, 2))}
	for _, j := range jobs {
		j.f.logSyncSeconds = 1
	}
	jobs[1].spec.Relay.Address = "198.18.0.3"
	jobs[1].spec.Relay.KeyFile = strings.Replace(jobs[1].spec.Relay.KeyFile, "relay.key", "relay2.key", 1)
	return c, jobs
}

func runCluster(jobs []*hostJob, commands ...string) []int {
	codes := make([]int, len(jobs))
	var all sync.WaitGroup
	for i, j := range jobs {
		all.Add(1)
		go func() {
			defer all.Done()
			codes[i] = j.run(commands[i])
		}()
	}
	all.Wait()
	return codes
}

const clusterMain = `python3 - <<'P'
import os, socket, time
if os.environ.get("KRATER_RESUME_STEP") == "7": print("resumed at 7"); raise SystemExit
s = socket.create_server(("machine-1", int(os.environ["KRATER_MASTER_PORT"])))
own = socket.create_server(("127.0.0.1", 7000)) # for this machine alone
c, who = s.accept()
c.settimeout(60)
print("from", who[0], flush=True)
got, began = 0, time.time()
while got < 300 << 20:
    d = c.recv(1 << 20)
    if not d: break
    got += len(d)
print("got", got >> 20, "MB at", int(got * 8 / 1e6 / (time.time() - began)), "Mb/s", flush=True)
c.sendall(b"thanks")
back = socket.create_connection((who[0], int(c.recv(100))), 10)
print("connected back to", back.recv(100).decode(), flush=True)
time.sleep(100)
P`

const clusterWorker = `python3 - <<'P'
import os, socket, time
if os.environ.get("KRATER_RESUME_STEP") == "7": print("resumed at 7"); raise SystemExit
def tries(where, port, wait=3):
    try: socket.create_connection((where, port), wait).close(); return True
    except OSError: return False
for _ in range(100):
    if tries(os.environ["KRATER_MASTER_ADDR"], 29500): break
    time.sleep(0.1)
P
python3 - <<'P'
import os, socket, time
if os.environ.get("KRATER_RESUME_STEP") == "7": raise SystemExit
def tries(where, port, wait=2):
    try: socket.create_connection((where, port), wait).close(); return True
    except OSError: return False
for name, where, port in [("its loopback service", "machine-1", 7000), ("the machine's address", "127.0.1.1", 21002),
        ("a machine that isn't", "198.19.0.3", 80), ("the relay", "198.18.0.1", 51821), ("the site", "10.77.0.2", 8099)]:
    print("REACHED" if tries(where, port) else "closed", name, flush=True)
for link in (b"krater0", b"krater1"): # a job may choose a link: the rules are for each
    for where in ("10.77.0.2", "198.18.0.2", "192.168.1.1") + (("198.19.0.1",) if link == b"krater0" else ()):
        s = socket.socket(); s.settimeout(1)
        try: s.setsockopt(socket.SOL_SOCKET, 25, link); s.connect((where, 443)); print("REACHED", where, "over", link)
        except OSError: pass
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.sendto(b"x", ("198.19.0.1", 9))
print("internet", tries("44.30.0.3", 443, 5), flush=True)
P
[ "$KRATER_RESUME_STEP" = 7 ] || sleep 100`

// The transfer has a connection of its own, after the checks. Then it listens as Gloo and NCCL do, on any port of the
// address that the link they are told to use has, which is also what this machine's own name leads to.
const clusterSender = `[ "$KRATER_RESUME_STEP" = 7 ] && echo resumed at 7 && exit
python3 -c '
import fcntl, os, socket, struct, time
for _ in range(100):
    try: s = socket.create_connection(("machine-1", 29500), 5); break
    except OSError: time.sleep(0.1)
s.settimeout(60)
b = b"x" * (1 << 20)
for _ in range(300): s.sendall(b)
link = struct.pack("256s", os.environ["GLOO_SOCKET_IFNAME"].encode())
own = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, link)[20:24])
back = socket.create_server((own, 0))
answer = s.recv(100).decode()
s.sendall(str(back.getsockname()[1]).encode())
back.accept()[0].sendall(b"%s, %s" % (own.encode(), socket.gethostbyname(socket.gethostname()).encode()))
print("answer", answer, "by", s.getsockname()[0], flush=True)'
sleep 100`

func TestSandboxTheMachinesOfAClusterReachEachOther(t *testing.T) {
	c, jobs := clusterJobs(t)
	began := time.Now()
	go func() {
		for end := time.Now().Add(80 * time.Second); time.Now().Before(end); time.Sleep(200 * time.Millisecond) {
			if strings.Contains(jobs[1].log(), "answer") || strings.Contains(jobs[0].log(), "Traceback") {
				break
			}
		}
		t.Logf("the first round took %s", time.Since(began).Round(time.Second))
		began = time.Now()
		c.nextRound(7)
	}()
	codes := runCluster(jobs, clusterMain, clusterSender)
	t.Logf("the second round took %s", time.Since(began).Round(time.Second))
	logs := []string{jobs[0].log(), jobs[1].log()}
	if codes[0] != 0 || codes[1] != 0 {
		t.Errorf("they ended with %v", codes)
	}
	for i, wants := range [][]string{{"from 198.19.0.2\n", "got 300 MB", "connected back to 198.19.0.2, 198.19.0.2\n", "resumed at 7"}, {"answer thanks by 198.19.0.2", "resumed at 7"}} {
		for _, want := range wants {
			if !strings.Contains(logs[i], want) {
				t.Errorf("machine %d's log lacks %q:\n%s", i+1, want, logs[i])
			}
		}
		if strings.Contains(logs[i], "127.0.1.") || strings.Contains(logs[i], fmt.Sprint(hostClusterPort+1)) {
			t.Errorf("machine %d's log tells the machines' addresses:\n%s", i+1, logs[i])
		}
	}
	t.Log(logs[0])
}

func TestSandboxAClustersLinkLeadsNowhereElse(t *testing.T) {
	c, jobs := clusterJobs(t)
	go func() {
		for end := time.Now().Add(80 * time.Second); time.Now().Before(end); time.Sleep(200 * time.Millisecond) {
			if strings.Contains(jobs[1].log(), "internet") {
				break
			}
		}
		c.nextRound(7)
	}()
	runCluster(jobs, clusterMain, clusterWorker)
	log := jobs[1].log()
	if strings.Contains(log, "REACHED") || strings.Count(log, "closed") != 5 || !strings.Contains(log, "internet True") {
		t.Errorf("machine 2 found:\n%s", log)
	}
}

func TestSandboxAMachineWhoseOthersDontAnswerStartsNothing(t *testing.T) {
	defer func(d time.Duration) { peerPatience = d }(peerPatience)
	_, jobs := clusterJobs(t)
	box := jobs[0].box()
	plan := aPlan(2)
	plan.Peers[0].Local, plan.Peers[0].Remote = "127.0.1.1", "127.0.1.2"
	box.Join(plan)
	jobs[0].image(jobs[0].spec.SIF)
	var out strings.Builder
	_, err := box.Start("echo ran", nil, &out)
	if err == nil || err.Error() != "no answer from machine 2" || strings.Contains(out.String(), "ran") {
		t.Errorf("Start: %v\n%s", err, out.String())
	}
	if _, up := box.Silent(); up {
		t.Error("links are left")
	}
}

func TestSandboxAWeakenedClusterStartsNothing(t *testing.T) {
	// The guard must see krater1 as it was ordered, and no job on its own may have one.
	_, jobs := clusterJobs(t)
	box := jobs[0].box()
	box.alterOrder = func(o *guardOrder) { o.Cluster = "198.19.0.1" }
	var out strings.Builder
	if _, err := box.Start("echo ran", nil, &out); err == nil || strings.Contains(out.String(), "ran") {
		t.Errorf("a job started without the link that it should have: %v", err)
	}
}

// linkedBoxes are two sandboxes of one cluster without the runners around them.
func linkedBoxes(t *testing.T) []*apptainerBox {
	t.Helper()
	_, jobs := clusterJobs(t)
	plans, public := make([]*clusterPlan, 2), make([]string, 2)
	for i := range plans {
		private, key, err := newLinkKey()
		must(t, err)
		plans[i], public[i] = &clusterPlan{Number: i + 1, Machines: 2, Private: private}, key
	}
	var boxes []*apptainerBox
	for i, j := range jobs {
		other := 1 - i
		plans[i].Peers = []clusterPeer{{Number: other + 1, PublicKey: public[other], Local: fmt.Sprint("127.0.1.", i+1), Remote: fmt.Sprint("127.0.1.", other+1)}}
		j.image(j.spec.SIF)
		box := j.box()
		box.Join(plans[i])
		boxes = append(boxes, box)
	}
	return boxes
}

// startLinked starts one of the linked boxes, and again if another doesn't answer, as the runners do.
func startLinked(box *apptainerBox, command string, out io.Writer) (*exec.Cmd, error) {
	cmd, err := box.Start(command, nil, out)
	if missing := (errPeers{}); errors.As(err, &missing) {
		return box.Start(command, nil, out)
	}
	return cmd, err
}

func TestSandboxMachinesWhoseJobsSendNothingStillHearEachOther(t *testing.T) {
	boxes := linkedBoxes(t)
	for i, box := range boxes {
		box.Linked(func(context.Context, peerNetwork) error { return nil })
		cmd := make(chan *exec.Cmd, 1)
		go func() {
			started, err := startLinked(box, "sleep 100", io.Discard)
			if err != nil {
				t.Errorf("machine %d: %v", i+1, err)
			}
			cmd <- started
		}()
		t.Cleanup(func() {
			if c := <-cmd; c != nil {
				box.Kill(c)
			}
		})
	}
	// Longer than what the handshakes at the start account for. The first seconds are for the start itself.
	time.Sleep(5*time.Second + 4*clusterKeepalive)
	for i, box := range boxes {
		box.mu.Lock()
		peers := box.peers
		box.mu.Unlock()
		if len(peers) != 1 {
			t.Fatalf("machine %d has %d links", i+1, len(peers))
		}
		if quiet := time.Since(time.Unix(0, peers[0].last.Load())); quiet > 2*clusterKeepalive {
			t.Errorf("machine %d heard nothing from machine %d for %s", i+1, peers[0].number, quiet)
		}
	}
}

func TestSandboxTheRunnersOfAClusterHaveAPortThatNoJobReaches(t *testing.T) {
	boxes := linkedBoxes(t)
	boxes[0].Linked(func(_ context.Context, network peerNetwork) error {
		go func() {
			for {
				c, err := network.Accept()
				if err != nil {
					return
				}
				go func() {
					defer c.Close()
					what := make([]byte, 1)
					if _, err := io.ReadFull(c, what); err != nil {
						return
					}
					switch what[0] {
					case 'e': // echo
						_, _ = c.Write(what)
					case 'b': // it breaks off
						_, _ = c.Write(make([]byte, 100_000))
						_ = c.(*net.TCPConn).SetLinger(0)
					case 'm': // much
						for range 300 {
							if _, err := c.Write(make([]byte, 1<<20)); err != nil {
								return
							}
						}
					}
				}()
			}
		}()
		return nil
	})
	boxes[1].Linked(func(ctx context.Context, network peerNetwork) error {
		say := func(c net.Conn, what string) error { _, err := c.Write([]byte(what)); return err }
		for i := range 40 { // five times as many as there are sockets
			c, err := network.Dial(ctx, 1)
			if err != nil {
				return fmt.Errorf("connection %d: %w", i, err)
			}
			_ = c.SetDeadline(time.Now().Add(10 * time.Second))
			switch i % 4 {
			case 0, 1:
				if err := say(c, "e"); err != nil {
					return fmt.Errorf("connection %d: %w", i, err)
				}
				if got, err := io.ReadAll(c); err != nil || string(got) != "e" {
					return fmt.Errorf("connection %d: %q, %w", i, got, err)
				}
			case 2:
				_ = say(c, "b")
				_, _ = io.ReadAll(c)
			case 3: // this end breaks off
				_ = say(c, "m")
				_, _ = io.ReadFull(c, make([]byte, 1000))
			}
			c.Close()
		}
		var open []net.Conn
		for range runnerSockets {
			c, err := network.Dial(ctx, 1)
			if err != nil {
				return fmt.Errorf("all at once: %w", err)
			}
			open = append(open, c)
		}
		short, cancel := context.WithTimeout(ctx, 300*time.Millisecond)
		defer cancel()
		if _, err := network.Dial(short, 1); !errors.Is(err, context.DeadlineExceeded) {
			return fmt.Errorf("one more than there are sockets: %v", err)
		}
		for _, c := range open {
			c.Close()
		}
		c, err := network.Dial(ctx, 1)
		if err != nil {
			return err
		}
		defer c.Close()
		began := time.Now()
		_ = say(c, "m")
		n, err := io.Copy(io.Discard, c)
		t.Logf("%d MB at %d Mb/s", n>>20, int(float64(n)*8/1e6/time.Since(began).Seconds()))
		return err
	})
	var logs [2]strings.Builder
	commands := []string{`python3 -c '
import socket
s = socket.create_server(("0.0.0.0", 7100)); c, _ = s.accept(); print("the jobs reach each other", c.recv(9)); c.recv(9)'`, `python3 -c '
import socket, time
def tries(where, port, mark=None):
    s = socket.socket(); s.settimeout(1)
    try:
        if mark: s.setsockopt(socket.SOL_SOCKET, 36, mark)
        s.connect((where, port)); return "REACHED"
    except OSError as e: return "closed (%s)" % e
for where in ("machine-1", "machine-2", "127.0.0.1"): print(where, tries(where, 21100))
print("with the mark", tries("machine-1", 21100, 0x6b72))
for _ in range(100):
    try: s = socket.create_connection(("machine-1", 7100), 2); break
    except OSError: time.sleep(0.1)
s.sendall(b"hello")'`}
	var all sync.WaitGroup
	for i, box := range boxes {
		all.Add(1)
		go func() {
			defer all.Done()
			cmd, err := startLinked(box, commands[i], &logs[i])
			if err != nil {
				t.Errorf("machine %d: %v", i+1, err)
				return
			}
			_ = cmd.Wait()
			<-box.copied
		}()
	}
	all.Wait()
	t.Log(logs[1].String())
	if log := logs[1].String(); strings.Contains(log, "REACHED") || strings.Count(log, "closed") != 4 || !strings.Contains(log, "with the mark closed ([Errno 1]") {
		t.Errorf("a job found a runner's port:\n%s", log)
	}
	if !strings.Contains(logs[0].String(), "the jobs reach each other b'hello'") {
		t.Errorf("machine 1: %s", logs[0].String())
	}
}

func TestSandboxAStepIsCopiedAndComesBack(t *testing.T) {
	c, jobs := clusterJobs(t)
	c.fetches = true
	var folders []string
	for _, j := range jobs {
		j.spec.Copies, j.spec.Limits.CopiesBytes = j.folder+"-copies", 2<<30
		must(t, os.Mkdir(j.spec.Copies, 0o700))
		folders = append(folders, j.spec.Copies)
	}
	command := `cd $KRATER_CHECKPOINT_DIR
[ -n "$KRATER_RESUME_STEP" ] && sha256sum step-7/deep/weights && exit
mkdir -p step-7/deep; dd if=/dev/urandom of=step-7/deep/weights bs=1M count=200; sha256sum step-7/deep/weights; touch step-7/DONE
ls -d /krater/* | tr '\n' ' '; sleep 100`
	go func() {
		deadline := time.Now().Add(70 * time.Second)
		saved := func(j *hostJob) bool {
			_, err := os.Stat(filepath.Join(j.folder, "data", "checkpoints", "step-7", stepDone))
			return err == nil
		}
		for !(saved(jobs[0]) && saved(jobs[1])) && time.Now().Before(deadline) {
			time.Sleep(100 * time.Millisecond)
		}
		c.mu.Lock()
		c.copies = map[int]map[string]any{1: {"step": 7, "to": 2}, 2: {"step": 7, "to": 1}}
		c.mu.Unlock()
		whole := func(i, number int) bool {
			_, err := os.Stat(filepath.Join(folders[i], fmt.Sprint(number), "step-7.r1"))
			return err == nil
		}
		for !(whole(0, 2) && whole(1, 1)) && time.Now().Before(deadline) {
			time.Sleep(100 * time.Millisecond)
		}
		// Another machine takes the second one's place: it has nothing.
		err := os.RemoveAll(filepath.Join(jobs[1].folder, "data", "checkpoints", "step-7"))
		c.mu.Lock()
		c.copies, c.fetch = nil, []map[string]any{{"machine": 2, "step": 7, "from": 1}}
		c.mu.Unlock()
		c.nextRound(7)
		if err != nil {
			t.Error(err)
		}
	}()
	codes := runCluster(jobs, command, command)
	for i, j := range jobs {
		log := j.log()
		t.Logf("machine %d (%d):\n%s", i+1, codes[i], log)
		var sums []string
		for _, line := range strings.Split(log, "\n") {
			if f := strings.Fields(line); len(f) > 1 && f[len(f)-1] == "step-7/deep/weights" {
				sums = append(sums, f[len(f)-2])
			}
		}
		if len(sums) != 2 || sums[0] != sums[1] || codes[i] != 0 {
			t.Errorf("machine %d has %v", i+1, sums)
		}
		if strings.Contains(log, "copies") {
			t.Errorf("machine %d's job sees the folder for copies", i+1)
		}
	}
	// Both runners are in this process, which has one log: the line may be in either job's. The sums above say that
	// the second machine, whose step was deleted, has the same bytes again.
	if !strings.Contains(jobs[0].log()+jobs[1].log(), "got step 7: 200 MB") {
		t.Error("the second machine didn't get its step from the first")
	}
}

func TestWhichAddressesTheOtherMachinesMayUse(t *testing.T) {
	for text, want := range map[string]bool{"10.1.2.3": true, "172.20.0.1": true, "192.168.1.1": true, "44.66.0.1": true,
		"127.0.0.1": false, "169.254.1.1": false, "100.101.1.1": false, "198.18.0.2": false, "203.0.113.7": false, "0.0.0.0": false,
		"224.0.0.1": false, "255.255.255.255": false, "2001:4860::1": false} {
		if got := forPeers(netip.MustParseAddr(text)); got != want {
			t.Errorf("%s: %v", text, got)
		}
	}
	cards := []localAddress{{"44.66.0.1", 24, 100000}, {"10.0.0.1", 24, 1000}, {"10.5.0.1", 24, 10000}}
	slices.SortStableFunc(cards, byUse)
	if cards[0].Address != "10.5.0.1" || cards[1].Address != "10.0.0.1" || cards[2].Address != "44.66.0.1" {
		t.Errorf("in the order %+v", cards)
	}
	peers := []clusterPeer{{Number: 2, Local: "10.5.0.1"}, {Number: 3, Local: "10.5.0.1"}}
	if got := slowest(inUse(cards, peers)); got != 10000 {
		t.Errorf("the network in use has %d Mb/s", got)
	}
}
