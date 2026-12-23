package main

import (
	"fmt"
	"os"
	"path/filepath"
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

func TestPacketsArriveAsTheyWereSent(t *testing.T) {
	pair := func(a, b int) (int, int) {
		x, err := loopbackSocket(a, b)
		must(t, err)
		y, err := loopbackSocket(b, a)
		must(t, err)
		return x, y
	}
	source, in := pair(23101, 23102)
	between, across := pair(23103, 23104)
	out, sink := pair(23105, 23106)
	first, second := startPeerLink(1, in, between), startPeerLink(2, across, out)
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
			if _, err := syscall.Write(source, packet); err != nil {
				t.Fatal(err)
			}
		}
		for i, size := range sizes {
			n, err := syscall.Read(sink, received)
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
	second.last.Store(1)
	if silent, _ := (peerLinks{second}).silent(); !slices.Equal(silent, []int{2}) {
		t.Errorf("silent: %v", silent)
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
	c, jobs := clusterJobs(t)
	_ = c
	box := jobs[0].box()
	box.alterOrder = func(o *guardOrder) { o.Cluster = "198.19.0.1" }
	var out strings.Builder
	if _, err := box.Start("echo ran", nil, &out); err == nil || strings.Contains(out.String(), "ran") {
		t.Errorf("a job started without the link that it should have: %v", err)
	}
}
