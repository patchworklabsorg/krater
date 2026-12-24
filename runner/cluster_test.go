package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeCluster is Krater's side of a cluster job (krater/compute/clusters.py), as short as the tests allow.
type fakeCluster struct {
	mu       sync.Mutex
	machines int
	round    int
	restarts int
	over     bool
	joined   map[int]map[string]any // of this round
	exits    map[int]int
	beats    map[int][]map[string]any
	resume   *int64
	fetches  bool
	fetch    []map[string]any
	copies   map[int]map[string]any // each machine's order
	keep     []int64
	stored   *int64           // the newest step that all have in storage
	failed   []map[string]any // what the machines couldn't fetch
	ports    map[int]string   // where each one's runner listens now
	address  string           // what a machine's number is put after for its own; blank: 10.0.0.
}

func newFakeCluster(machines int) *fakeCluster {
	return &fakeCluster{machines: machines, round: 1, joined: map[int]map[string]any{}, exits: map[int]int{},
		beats: map[int][]map[string]any{}}
}

func (c *fakeCluster) nextRound(resume int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.round++
	c.restarts++
	c.joined, c.exits, c.resume = map[int]map[string]any{}, map[int]int{}, &resume
}

func (c *fakeCluster) end() {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.over = true
}

// machine is a Krater for the runner with this number: the usual one, and the cluster's part.
func (c *fakeCluster) machine(t *testing.T, number int) *fakeKrater {
	f := newFakeKrater(t)
	f.server.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := strings.TrimPrefix(r.URL.Path, "/runner/v1")
		if path != "/cluster/join" && path != "/cluster/ended" && path != "/cluster/fetch-failed" && path != "/start" && path != "/heartbeat" {
			f.handle(w, r)
			return
		}
		data, _ := io.ReadAll(r.Body)
		var body map[string]any
		_ = json.Unmarshal(data, &body)
		c.mu.Lock()
		defer c.mu.Unlock()
		state := "going"
		if c.over {
			state = "over"
		}
		switch path {
		case "/start", "/heartbeat":
			r.Body = io.NopCloser(strings.NewReader(string(data)))
			rec := httptest.NewRecorder()
			f.handle(rec, r)
			var answer map[string]any
			_ = json.Unmarshal(rec.Body.Bytes(), &answer)
			answer["cluster"] = map[string]any{"number": number, "machines": c.machines, "round": c.round, "state": state,
				"fetches": c.fetches, "copy": c.copies[number], "keep": append([]int64{}, c.keep...), "stored": c.stored}
			if said, ok := body["cluster"].(map[string]any); ok {
				c.beats[number] = append(c.beats[number], said)
			}
			f.writeJSON(w, answer)
			return
		case "/cluster/join":
			c.joined[number] = body
			answer := map[string]any{"state": "wait", "round": c.round, "ready": len(c.joined)}
			if len(c.joined) == c.machines {
				peers := []map[string]any{}
				for n, other := range c.joined {
					if n != number {
						at := c.address
						if at == "" {
							at = "10.0.0."
						}
						peers = append(peers, map[string]any{"number": n, "public_key": other["public_key"],
							"local": fmt.Sprint(at, number), "remote": fmt.Sprint(at, n)})
					}
				}
				answer = map[string]any{"state": "ready", "round": c.round, "peers": peers, "restarts": c.restarts, "resume_step": c.resume,
					"fetch": c.fetch}
			}
			if c.over {
				answer = map[string]any{"state": "over"}
			}
			f.writeJSON(w, answer)
		case "/cluster/fetch-failed":
			c.failed = append(c.failed, body)
			c.round++
			c.restarts++
			c.joined, c.exits, c.fetch = map[int]map[string]any{}, map[int]int{}, nil
			f.writeJSON(w, map[string]any{"state": "again", "round": c.round})
		case "/cluster/ended":
			if int(body["round"].(float64)) != c.round {
				state = "again"
			} else {
				c.exits[number] = int(body["exit_code"].(float64))
				if len(c.exits) == c.machines {
					c.over, state = true, "over"
				} else if !c.over {
					state = "wait"
				}
			}
			f.writeJSON(w, map[string]any{"state": state, "round": c.round})
		}
	})
	return f
}

// linkedSandbox is a plainSandbox that says that it has links.
type linkedSandbox struct {
	plainSandbox
	mu      sync.Mutex
	plans   []*clusterPlan
	up      bool
	quiet   []int
	traffic map[int]linkTotals
	refuse  []error // of the next starts
	envs    [][]string
	noCard  int // how often it has no address

	number  int
	cluster *fakeCluster
	linked  func(context.Context, peerNetwork) error
	network net.Listener
	cancel  context.CancelFunc
}

func (s *linkedSandbox) Linked(do func(context.Context, peerNetwork) error) { s.linked = do }

// loopback is the machines' network: each has its own number at the end of its address, as on the links.
type loopback struct {
	net.Listener
	number  int
	cluster *fakeCluster
}

func (l *loopback) Dial(ctx context.Context, machine int) (net.Conn, error) {
	l.cluster.mu.Lock()
	to := l.cluster.ports[machine]
	l.cluster.mu.Unlock()
	if to == "" {
		return nil, errors.New("it has no links")
	}
	from := &net.TCPAddr{IP: net.IPv4(127, 0, 0, byte(l.number))}
	return (&net.Dialer{LocalAddr: from, Timeout: time.Second}).DialContext(ctx, "tcp", to)
}

func (s *linkedSandbox) meet() error {
	if s.linked == nil {
		return nil
	}
	l, err := net.Listen("tcp", fmt.Sprintf("127.0.0.%d:0", s.number))
	if err != nil {
		return err
	}
	s.cluster.mu.Lock()
	if s.cluster.ports == nil {
		s.cluster.ports = map[int]string{}
	}
	s.cluster.ports[s.number] = l.Addr().String()
	s.cluster.mu.Unlock()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	s.mu.Lock()
	s.up, s.network, s.cancel = true, l, cancel
	s.mu.Unlock()
	if err := s.linked(ctx, &loopback{l, s.number, s.cluster}); err != nil {
		s.down()
		return err
	}
	return nil
}

func (s *linkedSandbox) down() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.up = false
	if s.network != nil {
		s.network.Close()
		s.network = nil
	}
}

func (s *linkedSandbox) Abort() {
	s.mu.Lock()
	if s.cancel != nil {
		s.cancel()
	}
	s.mu.Unlock()
}

func (s *linkedSandbox) Addresses() ([]localAddress, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.noCard > 0 {
		s.noCard--
		return nil, nil
	}
	return []localAddress{{Address: "10.0.0.1", Prefix: 24, Mbps: 1000}}, nil
}

func (s *linkedSandbox) Join(plan *clusterPlan) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.plans = append(s.plans, plan)
}

func (s *linkedSandbox) Silent() ([]int, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.quiet, s.up
}

func (s *linkedSandbox) Carried() map[int]linkTotals {
	s.mu.Lock()
	defer s.mu.Unlock()
	return maps.Clone(s.traffic)
}

func (s *linkedSandbox) Start(command string, env []string, out io.Writer) (*exec.Cmd, error) {
	s.mu.Lock()
	if len(s.refuse) > 0 {
		defer s.mu.Unlock()
		err := s.refuse[0]
		s.refuse = s.refuse[1:]
		return nil, err
	}
	s.mu.Unlock()
	if err := s.meet(); err != nil {
		return nil, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.up, s.envs = true, append(s.envs, env)
	return s.plainSandbox.Start(command, env, out)
}

func (s *linkedSandbox) Kill(cmd *exec.Cmd) {
	s.down()
	s.plainSandbox.Kill(cmd)
}

func (s *linkedSandbox) starts() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.envs)
}

func quickRounds(t *testing.T) {
	join, again := joinPause, clusterRetry
	joinPause, clusterRetry = 20*time.Millisecond, 100*time.Millisecond
	t.Cleanup(func() { joinPause, clusterRetry = join, again })
}

type memberRun struct {
	f    *fakeKrater
	box  *linkedSandbox
	cfg  Config
	stop chan StopRequest
	done chan struct{}
	code int
	err  error
}

// start runs a machine's runner beside the test. The others' lines go to the same log, so tests read stored files.
func (c *fakeCluster) start(t *testing.T, number int, command string, prepare func(*memberRun)) *memberRun {
	m := &memberRun{f: c.machine(t, number), box: &linkedSandbox{number: number, cluster: c}, stop: make(chan StopRequest, 1), done: make(chan struct{})}
	m.f.command = command
	m.cfg = onHost(t, m.f, m.box, m.stop)
	m.f.command = strings.ReplaceAll(command, "$DIR", m.cfg.CheckpointDir)
	if prepare != nil {
		prepare(m)
	}
	go func() {
		defer close(m.done)
		m.code, m.err = Run(context.Background(), m.cfg, http.DefaultClient, http.DefaultClient, noGPU)
	}()
	return m
}

func (m *memberRun) wait(t *testing.T) {
	t.Helper()
	select {
	case <-m.done:
	case <-time.After(30 * time.Second):
		t.Fatal("the runner didn't end")
	}
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(20 * time.Second); !ok(); time.Sleep(20 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("it didn't happen: %s", what)
		}
	}
}

func TestTheMachinesOfAClusterStartTogetherAndEndTogether(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	one := c.start(t, 1, "env > $DIR/env", nil)
	time.Sleep(200 * time.Millisecond)
	if one.box.starts() != 0 {
		t.Fatal("machine 1 started without machine 2")
	}
	two := c.start(t, 2, "sleep 0.5; exit 0", nil)
	one.wait(t)
	two.wait(t)
	for _, m := range []*memberRun{one, two} {
		if m.code != 0 || m.err != nil || !slices.Equal(m.f.exitCodes, []int{0}) {
			t.Errorf("Run = %d, %v; Krater got %v", m.code, m.err, m.f.exitCodes)
		}
	}
	env := string(one.f.object("checkpoints/env"))
	for _, want := range []string{"KRATER_MACHINE=1", "KRATER_NODE_COUNT=2", "KRATER_NODE_RANK=0", "KRATER_MASTER_ADDR=198.19.0.1",
		"KRATER_MASTER_PORT=29500", "GLOO_SOCKET_IFNAME=krater1", "NCCL_SOCKET_IFNAME=krater1", "KRATER_RESUMED=0",
		"PET_NNODES=2", "PET_NODE_RANK=0", "PET_NPROC_PER_NODE=auto", "PET_MASTER_ADDR=198.19.0.1", "PET_MASTER_PORT=29500",
		"MASTER_ADDR=198.19.0.1", "MASTER_PORT=29500"} {
		if !strings.Contains(env, want+"\n") {
			t.Errorf("the command's environment lacks %s:\n%s", want, env)
		}
	}
	if strings.Contains(env, "KRATER_RESUME_STEP") {
		t.Error("a first start has a step to resume from")
	}
	if p := one.box.plans[0].Peers[0]; p.Number != 2 || p.PublicKey != c.joined[2]["public_key"] {
		t.Errorf("machine 1 was given %+v", p)
	}
	if len(c.beats[1]) == 0 { // one second for a heartbeat may be too little for a command that ends at once
		t.Log("no heartbeat with links")
	}
}

func TestAJobsOwnVariablesComeBeforeTheClusters(t *testing.T) {
	team := &clusterTeam{info: ClusterInfo{Number: 2, Machines: 3}}
	env := team.env([]string{"PET_NNODES=1", "MASTER_PORT=1234", "GLOO_SOCKET_IFNAME=lo"}, &joinAnswer{})
	for name, want := range map[string]string{"PET_NNODES": "1", "MASTER_PORT": "1234", "GLOO_SOCKET_IFNAME": "lo",
		"PET_NODE_RANK": "1", "PET_MASTER_PORT": "29500"} {
		var got []string
		for _, entry := range env {
			if value, ok := strings.CutPrefix(entry, name+"="); ok {
				got = append(got, value)
			}
		}
		if !slices.Equal(got, []string{want}) {
			t.Errorf("%s is %v, not %s", name, got, want)
		}
	}
}

func TestANewRoundStopsTheCommandAndStartsItAgainWithNewKeys(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	const command = `mkdir -p $DIR/step-5; echo x > $DIR/step-5/model; echo > $DIR/step-5/DONE
echo "$KRATER_RESUMED:$KRATER_RESUME_STEP" >> $DIR/starts; [ "$KRATER_RESUMED" = 1 ] || sleep 60`
	one, two := c.start(t, 1, command, nil), c.start(t, 2, command, nil)
	eventually(t, "both run", func() bool {
		c.mu.Lock()
		defer c.mu.Unlock()
		return len(c.beats[1]) > 0 && len(c.beats[2]) > 0
	})
	c.mu.Lock()
	first := c.joined[1]["public_key"]
	c.mu.Unlock()
	c.nextRound(5)
	one.wait(t)
	two.wait(t)
	if one.code != 0 || two.code != 0 {
		t.Errorf("they ended with %d and %d", one.code, two.code)
	}
	if got := string(one.f.object("checkpoints/starts")); got != "0:\n1:5\n" {
		t.Errorf("machine 1 started as %q", got)
	}
	if c.joined[1]["public_key"] == first || first == nil {
		t.Error("the new round has the old key")
	}
	if steps := c.joined[2]["steps"]; !reflect.DeepEqual(steps, []any{5.0}) {
		t.Errorf("machine 2 said it has the steps %v", steps)
	}
	if n := len(one.f.exitCodes); n != 1 {
		t.Errorf("%d exits were reported", n)
	}
}

func TestACrashIsReportedAndTheOthersCommandsStop(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	up := filepath.Join(t.TempDir(), "up") // machine 2's command is ready to be stopped
	one := c.start(t, 1, `until [ -e "`+up+`" ]; do sleep 0.05; done; exit 3`, nil)
	two := c.start(t, 2, `trap 'echo stopped > "$DIR/x"; exit 0' TERM; echo > "`+up+`"; while :; do sleep 0.1; done`, nil)
	eventually(t, "the crash is known", func() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.exits[1] == 3 })
	c.end()
	one.wait(t)
	two.wait(t)
	if !slices.Equal(one.f.exitCodes, []int{3}) || one.code != 3 {
		t.Errorf("machine 1 ended with %d, and Krater got %v", one.code, one.f.exitCodes)
	}
	if string(two.f.object("checkpoints/x")) != "stopped\n" || len(two.f.exitCodes) != 1 {
		t.Errorf("machine 2 didn't save: %v", keys(two.f.objects))
	}
}

func TestAMachineThatDoesntAnswerIsNamedAndTriedAgain(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	one := c.start(t, 1, "sleep 1.5", func(m *memberRun) {
		away := fmt.Errorf("%w", errPeers{[]int{2}})
		for range 20 {
			m.box.refuse = append(m.box.refuse, away)
		}
	})
	two := c.start(t, 2, "true", nil)
	one.wait(t)
	two.wait(t)
	if one.code != 0 || len(one.box.plans) != 1 {
		t.Errorf("it ended with %d after %d rounds", one.code, len(one.box.plans))
	}
	if !slices.ContainsFunc(c.beats[1], func(b map[string]any) bool { return reflect.DeepEqual(b["silent"], []any{2.0}) }) {
		t.Errorf("Krater heard %v", c.beats[1])
	}
}

// A card that is away when a round begins comes back. If it doesn't, another machine takes the place, and the others go on;
// only a cluster that never ran ends.
func TestAMachineWithoutAnAddressWaitsAndThenLeavesItsPlace(t *testing.T) {
	quickRounds(t)
	was := networkPatience
	defer func() { networkPatience = was }()
	networkPatience = 20 * time.Second
	c := newFakeCluster(2)
	one := c.start(t, 1, "true", func(m *memberRun) { m.box.noCard = 5 })
	two := c.start(t, 2, "true", nil)
	one.wait(t)
	two.wait(t)
	if one.code != 0 || one.err != nil || len(one.box.plans) != 1 {
		t.Errorf("a card that came back: %d, %v", one.code, one.err)
	}

	networkPatience = 200 * time.Millisecond
	for _, ran := range []bool{false, true} {
		c := newFakeCluster(2)
		one := c.start(t, 1, "sleep 60", func(m *memberRun) {
			if m.box.noCard = 1000; ran {
				m.box.noCard = 0
			}
		})
		if ran {
			two := c.start(t, 2, "sleep 60", nil)
			defer func() { c.end(); two.wait(t) }()
			eventually(t, "it runs", func() bool { return one.box.starts() > 0 })
			one.box.mu.Lock()
			one.box.noCard = 1000
			one.box.mu.Unlock()
			c.nextRound(1)
		}
		one.wait(t)
		if told := len(one.f.setupErrors) + len(one.f.exitCodes); one.code != SetupFailed || errors.Is(one.err, errNoNetwork) == false || (told == 0) != ran {
			t.Errorf("ran before: %v. Run = %d, %v; Krater was told %d times", ran, one.code, one.err, told)
		}
	}
}

func TestAClustersMachineThatIsTakenBackSavesAndReportsNoExit(t *testing.T) {
	quickRounds(t)
	for _, when := range []string{"while it runs", "while it waits for the others", "after its command ended"} {
		c := newFakeCluster(2)
		command := `echo x > $DIR/x; sleep 60`
		if when == "after its command ended" {
			command = "echo x > $DIR/x"
		}
		one := c.start(t, 1, command, nil)
		if when != "while it waits for the others" {
			two := c.start(t, 2, "sleep 60", nil)
			eventually(t, "it runs", func() bool { return one.box.starts() > 0 })
			time.Sleep(300 * time.Millisecond)
			defer func() { c.end(); two.wait(t) }()
		} else {
			time.Sleep(300 * time.Millisecond)
		}
		one.stop <- StopRequest{Why: "needed", Interrupted: true}
		one.wait(t)
		if one.code != ExitInterrupted || !errors.Is(one.err, errInterrupted) || len(one.f.exitCodes) != 0 {
			t.Errorf("%s: Run = %d, %v; Krater got %v", when, one.code, one.err, one.f.exitCodes)
		}
	}
}

func TestAMachineWithoutLinksJoinsNoCluster(t *testing.T) {
	c := newFakeCluster(2)
	f := c.machine(t, 1)
	f.command = "true"
	code, err := runSandboxed(t, f, &plainSandbox{}, nil)
	if code != SetupFailed || err == nil || len(f.setupErrors) != 1 {
		t.Errorf("Run = %d, %v; Krater got %v", code, err, f.setupErrors)
	}
}

func TestASmokeTestOfAClusterPasses(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	var runs []*memberRun
	for n := range 2 {
		runs = append(runs, c.start(t, n+1, "sleep 60", func(m *memberRun) { m.f.smokeSeconds = 1 }))
	}
	for _, m := range runs {
		m.wait(t)
	}
	if c.exits[1] != 0 || c.exits[2] != 0 || !slices.Equal(runs[0].f.smokeStops, []bool{true}) {
		t.Errorf("Krater heard %v and %v", c.exits, runs[0].f.smokeStops)
	}
}

// --- the parts ---

func aPlan(machines int) *clusterPlan {
	p := &clusterPlan{Number: 1, Machines: machines}
	p.Private, _, _ = newLinkKey()
	for n := 2; n <= machines; n++ {
		_, public, _ := newLinkKey()
		p.Peers = append(p.Peers, clusterPeer{Number: n, PublicKey: public, Local: "10.0.0.1", Remote: fmt.Sprintf("10.0.0.%d", n)})
	}
	return p
}

func TestTheEndsOfALinkDontAskAtTheSameTimeForever(t *testing.T) {
	every := func(number, peer int) string {
		p := &clusterPlan{Number: number, Machines: 3, Peers: []clusterPeer{{Number: peer, PublicKey: "k"}}}
		_, after, _ := strings.Cut(p.config(), "PersistentKeepalive = ")
		return strings.TrimSpace(after)
	}
	for _, ends := range [][2]int{{1, 2}, {1, 3}, {2, 3}} {
		if one, other := every(ends[0], ends[1]), every(ends[1], ends[0]); one == other || one != "5" || other != "6" {
			t.Errorf("machines %v: %s and %s", ends, one, other)
		}
	}
}

func TestAPlanThatCantBeRightIsRefused(t *testing.T) {
	if err := aPlan(15).check(); err != nil {
		t.Fatal(err)
	}
	for name, change := range map[string]func(*clusterPlan){
		"a machine too few":     func(p *clusterPlan) { p.Peers = p.Peers[1:] },
		"one number twice":      func(p *clusterPlan) { p.Peers[0].Number = 3 },
		"its own number":        func(p *clusterPlan) { p.Peers[0].Number = 1 },
		"a number that isn't":   func(p *clusterPlan) { p.Peers[0].Number = 4 },
		"no key":                func(p *clusterPlan) { p.Peers[0].PublicKey = "x\nAllowedIPs = 0.0.0.0/0" },
		"the same address":      func(p *clusterPlan) { p.Peers[0].Remote = "10.0.0.1" },
		"a name for an address": func(p *clusterPlan) { p.Peers[0].Remote = "example.org" },
		"IPv6":                  func(p *clusterPlan) { p.Peers[0].Remote = "fe80::1" },
	} {
		p := aPlan(3)
		change(p)
		if p.check() == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

func TestTheRulesLetAClusterToItsOwnMachinesOnly(t *testing.T) {
	plan := testPlan(t, nil, nil, nil)
	alone := plan.script()
	if strings.Contains(alone, clusterLink) {
		t.Error("a job on one machine has rules for others")
	}
	plan.Cluster = true
	script := plan.script()
	accept := strings.Index(script, `oifname "krater1" ip daddr 198.19.0.0/24 accept`)
	if accept < 0 || accept > strings.Index(script, "ip daddr 198.18.0.0/15 reject") {
		t.Errorf("the machines can't be reached:\n%s", script)
	}
	if strings.Count(script, clusterLink) != 2 || !strings.Contains(script, `iifname "krater1" ip saddr 198.19.0.0/24 accept`) {
		t.Errorf("the link has other rules than its two:\n%s", script)
	}
	if port := strings.Index(script, "tcp dport 21100 meta mark != 0x00006b72 drop"); port < 0 || port > strings.Index(script, `oifname "lo" accept`) || strings.Contains(alone, "21100") {
		t.Errorf("the runners' port is open to the job:\n%s", script)
	}
	if err := plan.check(strings.Replace(alone, "flush ruleset\n", "", 1)); err == nil {
		t.Error("rules without the cluster's pass for the right ones")
	}
}

func TestOnlyFinishedStepsCount(t *testing.T) {
	dir := t.TempDir()
	for _, path := range []string{"step-100/DONE", "step-300/DONE", "step-20/DONE", "step-400/model", "step-x/DONE", "other/DONE",
		"step-500/deeper/DONE", "DONE", "step--3/DONE"} {
		must(t, os.MkdirAll(filepath.Dir(filepath.Join(dir, path)), 0o755))
		must(t, os.WriteFile(filepath.Join(dir, path), nil, 0o644))
	}
	must(t, os.MkdirAll(filepath.Join(dir, "step-600", "DONE"), 0o755))
	files := (&Syncer{}).files()
	if got := finishedSteps(files, dir); !slices.Equal(got, []int64{20, 100, 300}) {
		t.Errorf("the finished steps are %v", got)
	}
	if got := finishedSteps(files, filepath.Join(dir, "none")); len(got) != 0 || got == nil {
		t.Errorf("no folder has the steps %v", got)
	}
}

func TestAStepsDoneIsStoredAfterItsFiles(t *testing.T) {
	f := newFakeKrater(t)
	var stored []string
	f.onPut = func(key string) { stored = append(stored, key) }
	s := NewSyncer(&API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}, "checkpoints", t.TempDir(), http.DefaultClient)
	must(t, os.MkdirAll(filepath.Join(s.Dir, "step-1"), 0o755))
	for _, name := range []string{"DONE", "a", "z"} {
		must(t, os.WriteFile(filepath.Join(s.Dir, "step-1", name), []byte("x"), 0o644))
	}
	f.unreadable = ""
	if n, err := s.Push(context.Background()); n != 3 || err != nil {
		t.Fatalf("Push = %d, %v", n, err)
	}
	if len(stored) != 3 || stored[2] != "checkpoints/step-1/DONE" {
		t.Errorf("stored in the order %v", stored)
	}

	// A file that doesn't go up keeps the DONE back, until it does.
	stored = nil
	must(t, os.WriteFile(filepath.Join(s.Dir, "step-1", "z"), []byte("changed"), 0o644))
	must(t, os.WriteFile(filepath.Join(s.Dir, "step-1", "DONE"), []byte("again"), 0o644))
	f.mu.Lock()
	f.storageFails = 1000
	f.mu.Unlock()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if _, err := s.Push(ctx); err == nil || len(stored) != 0 {
		t.Errorf("Push = %v, and stored %v", err, stored)
	}
	f.mu.Lock()
	f.storageFails = 0
	f.mu.Unlock()
	if n, err := s.Push(context.Background()); n != 2 || err != nil || stored[len(stored)-1] != "checkpoints/step-1/DONE" {
		t.Errorf("Push = %d, %v, and stored %v", n, err, stored)
	}
}

// Machine 2 saved step 8 in a run that was given up, and machine 1 didn't: all go on from step 7. The old step 8 must not
// count when machine 1 has written its new one.
func TestAStepOfARunThatWasGivenUpNoLongerCounts(t *testing.T) {
	quickRounds(t)
	c := newFakeCluster(2)
	from := int64(7)
	c.resume = &from
	stored := func(m *memberRun) {
		for _, name := range []string{"step-7/model", "step-7/DONE", "step-8/model", "step-8/DONE"} {
			m.f.objects["checkpoints/"+name] = []byte("x")
		}
	}
	const command = `ls $DIR/step-7 $DIR/step-8 2>&1 | grep DONE >> $DIR/seen; mkdir $DIR/step-8; echo new > $DIR/step-8/DONE; echo >> $DIR/runs
[ "$KRATER_RESUMED" = 1 ] || sleep 60`
	one, two := c.start(t, 1, command, stored), c.start(t, 2, command, stored)
	eventually(t, "both run", func() bool {
		for _, m := range []*memberRun{one, two} {
			if data, _ := os.ReadFile(filepath.Join(m.cfg.CheckpointDir, "runs")); len(data) != 1 {
				return false
			}
		}
		return true
	})
	if one.f.object("checkpoints/step-8/DONE") != nil || one.f.object("checkpoints/step-8/model") == nil || one.f.object("checkpoints/step-7/DONE") == nil {
		t.Errorf("a machine that comes in would restore %v", keys(one.f.objects))
	}
	c.nextRound(7)
	one.wait(t)
	two.wait(t)
	for _, m := range []*memberRun{one, two} {
		if seen := string(m.f.object("checkpoints/seen")); m.code != 0 || seen != "DONE\nDONE\n" {
			t.Errorf("it ended with %d; each run should see the DONE of step 7 alone: %q", m.code, seen)
		}
		if done := string(m.f.object("checkpoints/step-8/DONE")); done != "new\n" {
			t.Errorf("the step 8 of the last run isn't stored: %q", done)
		}
	}
}

func TestAStepThatTheJobDeletedLeavesStorageOnceALaterOneIsThere(t *testing.T) {
	for _, cluster := range []bool{true, false} {
		f := newFakeKrater(t)
		s := NewSyncer(&API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}, "checkpoints", t.TempDir(), http.DefaultClient)
		s.Steps = cluster
		write := func(names ...string) {
			for _, name := range names {
				must(t, os.MkdirAll(filepath.Dir(filepath.Join(s.Dir, name)), 0o755))
				must(t, os.WriteFile(filepath.Join(s.Dir, name), []byte("x"), 0o644))
			}
		}
		push := func() {
			t.Helper()
			if _, err := s.Push(context.Background()); err != nil {
				t.Fatal(err)
			}
		}
		write("best.pt", "step-1/model", "step-1/DONE", "step-2/model", "step-2/DONE")
		push()
		must(t, os.RemoveAll(filepath.Join(s.Dir, "step-1")))
		must(t, os.RemoveAll(filepath.Join(s.Dir, "step-2")))
		must(t, os.Remove(filepath.Join(s.Dir, "best.pt")))
		write("step-3/model")
		push()
		if len(f.deleted) != 0 {
			t.Errorf("no later step is whole, and %v went", f.deleted)
		}
		write("step-3/DONE")
		push()
		want := []string{"best.pt", "step-3/DONE", "step-3/model"}
		if !cluster {
			want = append(want, "step-1/DONE", "step-1/model", "step-2/DONE", "step-2/model")
		}
		slices.Sort(want)
		var got []string
		for name := range f.objects {
			got = append(got, strings.TrimPrefix(name, "checkpoints/"))
		}
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Errorf("cluster %v: stored are %v, not %v", cluster, got, want)
		}
	}
}

// A heartbeat says how fast each link was since the one before, by the machine's number only.
func TestABeatSaysHowFastEachLinkWas(t *testing.T) {
	box := &linkedSandbox{up: true, traffic: map[int]linkTotals{2: {1000, 2000}, 3: {0, 0}}}
	team := &clusterTeam{box: box, round: 1, checkpoints: &Syncer{Dir: t.TempDir()}}
	if _, has := team.beat()["links"]; has {
		t.Error("speeds with nothing to measure them from")
	}
	team.carriedAt = time.Now().Add(-10 * time.Second)
	box.traffic = map[int]linkTotals{2: {51000, 22000}, 3: {0, 100}, 4: {9, 9}} // 4 is new: it has no reading before
	beat := team.beat()
	links := beat["links"].([]linkSpeed)
	if len(links) != 2 || links[0].Machine != 2 || links[1].Machine != 3 || math.Abs(links[0].InBps-5000) > 50 ||
		math.Abs(links[0].OutBps-2000) > 20 || links[1].InBps != 0 || math.Abs(links[1].OutBps-10) > 1 {
		t.Errorf("links: %+v", links)
	}
	said, err := json.Marshal(map[string]any{"cluster": beat})
	must(t, err)
	t.Log("beat", string(said))
	if regexp.MustCompile(`\d+\.\d+\.\d+\.\d+`).Match(said) {
		t.Errorf("an address: %s", said)
	}
	box.up = false
	team.missing = []int{2}
	if _, has := team.beat()["links"]; has {
		t.Error("speeds of links that are down")
	}
	box.up = true
	if _, has := team.beat()["links"]; has {
		t.Error("speeds from before the links were down")
	}
}

// writeSteps writes the model and then the DONE of each step's folder.
func writeSteps(t *testing.T, dir string, steps ...int) {
	t.Helper()
	for _, n := range steps {
		folder := filepath.Join(dir, fmt.Sprintf("step-%d", n))
		must(t, os.MkdirAll(folder, 0o755))
		for _, name := range []string{"model", "DONE"} {
			must(t, os.WriteFile(filepath.Join(folder, name), []byte("x"), 0o644))
		}
	}
}

func dropStep(t *testing.T, dir string, n int) {
	t.Helper()
	must(t, os.RemoveAll(filepath.Join(dir, fmt.Sprintf("step-%d", n))))
}

func stepSyncer(f *fakeKrater, dir string) *Syncer {
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: http.DefaultClient}
	s := NewSyncer(api, "checkpoints", dir, http.DefaultClient)
	s.Steps = true
	return s
}

func pushed(t *testing.T, s *Syncer) {
	t.Helper()
	if _, err := s.Push(context.Background()); err != nil {
		t.Fatal(err)
	}
}

func wantStored(t *testing.T, f *fakeKrater, want ...string) {
	t.Helper()
	f.mu.Lock()
	defer f.mu.Unlock()
	var got []string
	for name := range f.objects {
		got = append(got, strings.TrimPrefix(name, "checkpoints/"))
	}
	slices.Sort(got)
	slices.Sort(want)
	if !slices.Equal(got, want) {
		t.Errorf("stored are %v, not %v", got, want)
	}
}

func refuseUpload(f *fakeKrater, name string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.refuse = name
}

// With a full quota the new step doesn't go up, and the old ones are what takes the room.
func TestOldStepsLeaveStorageThoughAnUploadFails(t *testing.T) {
	for _, full := range []string{"step-300/model", "step-300/DONE"} {
		f := newFakeKrater(t)
		s := stepSyncer(f, t.TempDir())
		writeSteps(t, s.Dir, 100, 200)
		pushed(t, s)
		dropStep(t, s.Dir, 100)
		writeSteps(t, s.Dir, 300)
		refuseUpload(f, full)
		if _, err := s.Push(context.Background()); err == nil {
			t.Errorf("%s: the refused upload isn't reported", full)
		}
		want := []string{"step-200/model", "step-200/DONE"}
		if full == "step-300/DONE" {
			want = append(want, "step-300/model")
		}
		wantStored(t, f, want...)
		refuseUpload(f, "")
		pushed(t, s)
		wantStored(t, f, "step-200/model", "step-200/DONE", "step-300/model", "step-300/DONE")
	}
}

// Both new steps came between two pushes, and only the first fits.
func TestAStepIsFinishedThoughALaterOneDoesNotFit(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 100)
	pushed(t, s)
	dropStep(t, s.Dir, 100)
	writeSteps(t, s.Dir, 200, 300)
	refuseUpload(f, "step-300/model")
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the refused upload isn't reported")
	}
	wantStored(t, f, "step-200/model", "step-200/DONE")
}

func TestOnlyDigitsMakeAStep(t *testing.T) {
	for name, want := range map[string]bool{
		"step-5/DONE": true, "step-007/a": true, "step-+5/a": false, "step--0/a": false, "step-/a": false, "step-5": false,
	} {
		if _, _, ok := stepOf(name); ok != want {
			t.Errorf("%s: %v", name, ok)
		}
	}
}

func TestAStepWithZerosInFrontIsSaidOnceInTheLog(t *testing.T) {
	var said bytes.Buffer
	log.SetOutput(&said)
	defer log.SetOutput(os.Stderr)
	team := &clusterTeam{}
	team.warnOfZeros(map[string]int64{"step-7/DONE": 7, "step-0/DONE": 0})
	if said.Len() != 0 {
		t.Errorf("a right name is complained about: %s", said.String())
	}
	team.warnOfZeros(map[string]int64{"step-007/DONE": 7})
	team.warnOfZeros(map[string]int64{"step-007/DONE": 7, "step-008/DONE": 8})
	if got := said.String(); strings.Count(got, "\n") != 1 || !strings.Contains(got, "step-007 isn't copied") || !strings.Contains(got, "in front, step-7") {
		t.Errorf("the log says %q", got)
	}
}

func TestAStepThatDidNotGoUpWholeDeletesNothing(t *testing.T) {
	for _, full := range []string{"step-200/model", "step-200/DONE"} {
		f := newFakeKrater(t)
		s := stepSyncer(f, t.TempDir())
		writeSteps(t, s.Dir, 100)
		pushed(t, s)
		dropStep(t, s.Dir, 100)
		writeSteps(t, s.Dir, 200)
		refuseUpload(f, full)
		for range 2 {
			if _, err := s.Push(context.Background()); err == nil {
				t.Errorf("%s: the refused upload isn't reported", full)
			}
		}
		if len(f.deleted) != 0 {
			t.Errorf("%s: no newer step is whole, and %v went", full, f.deleted)
		}
	}
}

func TestAFailedDeleteOfAStepIsTriedAgain(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 100)
	pushed(t, s)
	dropStep(t, s.Dir, 100)
	writeSteps(t, s.Dir, 200)
	f.mu.Lock()
	f.deleteFails = 1
	f.mu.Unlock()
	pushed(t, s)
	wantStored(t, f, "step-100/model", "step-100/DONE", "step-200/model", "step-200/DONE")
	pushed(t, s)
	wantStored(t, f, "step-200/model", "step-200/DONE")
}

// In a jail the Syncer forgets the files that are gone. A step's stay known until they have left storage.
func TestADeletedStepStaysKnownThroughAPartWalk(t *testing.T) {
	f := newFakeKrater(t)
	jailedOne, dir, _ := jailedSyncer(t, f)
	jailedOne.Steps = true
	writeSteps(t, dir, 100)
	pushed(t, jailedOne)
	dropStep(t, dir, 100)
	writeSteps(t, dir, 200)
	must(t, os.MkdirAll(filepath.Join(dir, "a", "b", "c"), 0o755))
	lower(t, &jailMaxDepth, 2)
	if _, err := jailedOne.Push(context.Background()); !errors.Is(err, errPartWalked) {
		t.Fatalf("Push = %v, want errPartWalked", err)
	}
	if len(f.deleted) != 0 {
		t.Errorf("part of the folder wasn't looked at, and %v went", f.deleted)
	}
	wantStored(t, f, "step-100/model", "step-100/DONE", "step-200/model", "step-200/DONE")
	must(t, os.RemoveAll(filepath.Join(dir, "a")))
	pushed(t, jailedOne)
	wantStored(t, f, "step-200/model", "step-200/DONE")
}

func TestADeletedStepStaysKnownUntilALaterOneIsDone(t *testing.T) {
	f := newFakeKrater(t)
	s, dir, _ := jailedSyncer(t, f)
	s.Steps = true
	writeSteps(t, dir, 100)
	pushed(t, s)
	dropStep(t, dir, 100)
	writeSteps(t, dir, 200)
	must(t, os.Remove(filepath.Join(dir, "step-200", "DONE")))
	pushed(t, s)
	writeSteps(t, dir, 200)
	pushed(t, s)
	wantStored(t, f, "step-200/model", "step-200/DONE")
}

// Only step-<n>/DONE finishes a step. A file DONE deeper in the folder is one of its files like any other.
func TestADeeperDoneNeitherFinishesAStepNorIsLeftOut(t *testing.T) {
	f := newFakeKrater(t)
	s := stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 100)
	pushed(t, s)
	deeper := filepath.Join(s.Dir, "step-200", "sub", "DONE")
	must(t, os.MkdirAll(filepath.Dir(deeper), 0o755))
	must(t, os.WriteFile(deeper, []byte("x"), 0o644))
	dropStep(t, s.Dir, 100)
	pushed(t, s)
	if len(f.deleted) != 0 {
		t.Errorf("step 200 has no DONE, and %v went", f.deleted)
	}

	// One that was written again, and is held back because a file beside it was refused, isn't stored as it is.
	f = newFakeKrater(t)
	s = stepSyncer(f, t.TempDir())
	writeSteps(t, s.Dir, 100, 200)
	deeper = filepath.Join(s.Dir, "step-200", "sub", "DONE")
	must(t, os.MkdirAll(filepath.Dir(deeper), 0o755))
	must(t, os.WriteFile(deeper, []byte("x"), 0o644))
	pushed(t, s)
	must(t, os.WriteFile(deeper, []byte("again"), 0o644))
	must(t, os.WriteFile(filepath.Join(filepath.Dir(deeper), "model"), []byte("x"), 0o644))
	dropStep(t, s.Dir, 100)
	refuseUpload(f, "step-200/sub/model")
	if _, err := s.Push(context.Background()); err == nil {
		t.Error("the refused upload isn't reported")
	}
	if !slices.Equal(f.deleted, []string{"step-200/DONE"}) {
		t.Errorf("step 200 isn't stored as it is, so only its own DONE goes, not %v", f.deleted)
	}
}
