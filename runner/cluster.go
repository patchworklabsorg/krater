package main

import (
	"context"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"io/fs"
	"maps"
	"math"
	"net/netip"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// A cluster job runs on several machines together (docs/compute/clusters.md). Each has a runner like any other job's.
// This one also joins the others before it starts the command: it makes a key, tells Krater that and the machine's own
// addresses, and gets the others' when all are there. That is a round. When a machine is lost, or machines can't reach
// each other, Krater begins the next round: the runners stop their commands, keep their files, and join again.

// clusterRange has the machines' addresses in the job's own network: 198.19.0.<number>. It is part of jobRange, which
// no real network uses.
var clusterRange = netip.MustParsePrefix("198.19.0.0/24")

const (
	clusterLink = "krater1"
	// The most machines: their numbers are in an address and in port numbers.
	clusterMost = 64
	// Where the command of machine 1 listens by convention; Krater only passes it on.
	clusterPort = 29500
)

// errNoRelay: nothing is wrong with this machine or the job, but a job started now would have no internet.
var errNoRelay = errors.New("the relay doesn't answer, so this machine can't run jobs now")

func clusterAddress(number int) netip.Addr {
	a := clusterRange.Addr().As4()
	a[3] = byte(number)
	return netip.AddrFrom4(a)
}

// ClusterInfo is this machine's place in a cluster job, from /start.
type ClusterInfo struct {
	Number   int `json:"number"` // from 1
	Machines int `json:"machines"`
	// Fetches: this Krater can tell a machine to get a checkpoint from another one (joinAnswer.Fetch).
	Fetches bool `json:"fetches"`
}

// ClusterReply is what a heartbeat's answer says about the cluster.
type ClusterReply struct {
	Round int    `json:"round"`
	State string `json:"state"` // going, or over
	// Copy is the step to copy to another machine now; Keep are the steps that must stay where they are.
	Copy *copyOrder `json:"copy"`
	Keep []int64    `json:"keep"`
	// Stored is the newest step that every machine has in storage, and Safe the newest that is still whole when any one
	// machine is lost. Nil: there is none, or Krater doesn't say.
	Stored *int64 `json:"stored"`
	Safe   *int64 `json:"safe"`
}

type copyOrder struct {
	Step int64 `json:"step"`
	To   int   `json:"to"`
}

// stepFetch: before the round starts, a machine gets the step that all go on from. From 0 is Krater's storage, and from
// itself a copy that it has.
type stepFetch struct {
	Machine int   `json:"machine"`
	Step    int64 `json:"step"`
	From    int   `json:"from"`
}

// localAddress is one of this machine's own in its network. It goes to Krater, for the cluster's other machines only.
type localAddress struct {
	Address string `json:"address"`
	Prefix  int    `json:"prefix"`
	Mbps    int    `json:"mbps"` // the card's speed; 0: unknown
}

type clusterPeer struct {
	Number    int    `json:"number"`
	PublicKey string `json:"public_key"`
	Local     string `json:"local"` // the address of this machine's to use for that one
	Remote    string `json:"remote"`
}

type joinAnswer struct {
	State        string        `json:"state"` // wait, ready, over, or restore: download what is stored first
	Round        int           `json:"round"`
	Ready        int           `json:"ready"`
	AgainSeconds int           `json:"again_seconds"`
	Peers        []clusterPeer `json:"peers"`
	ResumeStep   *int64        `json:"resume_step"`
	Restarts     int           `json:"restarts"`
	Fetch        []stepFetch   `json:"fetch"`
}

// clusterPlan is what a sandbox needs to link its command to the other machines'.
type clusterPlan struct {
	Number, Machines int
	Private          string
	Peers            []clusterPeer
}

func (p *clusterPlan) check() error {
	if p.Number < 1 || p.Number > p.Machines || p.Machines > clusterMost || len(p.Peers) != p.Machines-1 {
		return errors.New("the cluster's plan has other machines than it says")
	}
	seen := map[int]bool{p.Number: true}
	for _, peer := range p.Peers {
		_, err := wireguardKey(peer.PublicKey)
		local, err1 := netip.ParseAddr(peer.Local)
		remote, err2 := netip.ParseAddr(peer.Remote)
		if err = errors.Join(err, err1, err2); err != nil || !local.Is4() || !remote.Is4() || local == remote {
			return errors.New("the cluster's plan has a machine that can't be reached")
		}
		if peer.Number < 1 || peer.Number > p.Machines || seen[peer.Number] {
			return errors.New("the cluster's plan numbers its machines wrongly")
		}
		seen[peer.Number] = true
	}
	return nil
}

// config is krater1's, for `wg setconf`. Each peer's encrypted side is a socket on namespace A's loopback.
//
// The two ends of a link have different keepalives. Two machines that ask each other for a handshake at the same instant
// both throw the answer away, and the next keepalive asks again: with the same one they could go on like that.
func (p *clusterPlan) config() string {
	var b strings.Builder
	fmt.Fprintf(&b, "[Interface]\nPrivateKey = %s\nListenPort = %d\n", p.Private, insideClusterPort)
	for _, peer := range p.Peers {
		keepalive := clusterKeepalive
		if p.Number > peer.Number {
			keepalive += time.Second
		}
		fmt.Fprintf(&b, "[Peer]\nPublicKey = %s\nAllowedIPs = %s/32\nEndpoint = 127.0.0.1:%d\nPersistentKeepalive = %d\n",
			peer.PublicKey, clusterAddress(peer.Number), outsideClusterPort+peer.Number, int(keepalive/time.Second))
	}
	return b.String()
}

// hosts are the names that the command knows the machines by. `krater` is this one.
func (p *clusterPlan) hosts() string {
	var b strings.Builder
	b.WriteString("127.0.0.1 localhost\n")
	for number := 1; number <= p.Machines; number++ {
		fmt.Fprintf(&b, "%s machine-%d", clusterAddress(number), number)
		if number == p.Number {
			b.WriteString(" " + boxName)
		}
		b.WriteString("\n")
	}
	return b.String()
}

const (
	insideClusterPort  = 51822 // krater1's, on namespace A's loopback; its peers' are after outsideClusterPort
	outsideClusterPort = 51900
	// On the machines' own network, machine 3 has port 21005 for machine 5, which has 21003 for machine 3. Both ends are
	// fixed, so a firewall that lets answers in lets these in. Below 32768, where systems begin to give ports out.
	hostClusterPort = 21000

	// WireGuard's, and a second more at the end with the higher number. Also how often a runner gives a sign of life.
	clusterKeepalive = 5 * time.Second
	// How long nothing came from a machine before this one says so: some signs of life (giveSignsOfLife).
	clusterSilence = 20 * time.Second
	boxName        = "krater"
)

// clusterSandbox is a Sandbox that can link its command to those on other machines.
type clusterSandbox interface {
	Sandbox
	Addresses() ([]localAddress, error)
	// Join is for the starts from now on. They fail with an errPeers when another machine doesn't answer.
	Join(*clusterPlan)
	// Silent are the machines that nothing comes from. `up` is false while there are no links.
	Silent() (numbers []int, up bool)
	// Carried is what went over the links that there are now, by the other machine's number.
	Carried() map[int]linkTotals
	// Linked is done at each start, when the links are up and before the command runs. Its error is the start's.
	Linked(func(context.Context, peerNetwork) error)
}

// linkTotals are the bytes that went over a link since the job's first start on this machine.
type linkTotals struct{ In, Out uint64 }

// linkSpeed is one link in a heartbeat: bytes per second since the last one. By the machine's number only, never by an
// address.
type linkSpeed struct {
	Machine int     `json:"machine"`
	InBps   float64 `json:"in_bps"`
	OutBps  float64 `json:"out_bps"`
}

// speeds says how fast each link was since the last call. A link that had no reading then is left out. t.mu is held.
func (t *clusterTeam) speeds(now map[int]linkTotals, at time.Time) []linkSpeed {
	seconds := at.Sub(t.carriedAt).Seconds()
	// Two beats close together say little: the next one measures from the same reading. Links that are down drop it.
	if len(t.carried) > 0 && len(now) > 0 && seconds < 1 {
		return nil
	}
	var out []linkSpeed
	for _, number := range slices.Sorted(maps.Keys(now)) {
		was, known := t.carried[number]
		if is := now[number]; known && seconds > 0 && is.In >= was.In && is.Out >= was.Out {
			out = append(out, linkSpeed{number, float64(is.In-was.In) / seconds, float64(is.Out-was.Out) / seconds})
		}
	}
	t.carried, t.carriedAt = now, at
	return out
}

// errPeers: the links to these machines didn't come up.
type errPeers struct{ Numbers []int }

func (e errPeers) Error() string {
	words := make([]string, len(e.Numbers))
	for i, n := range e.Numbers {
		words[i] = strconv.Itoa(n)
	}
	return "no answer from machine " + strings.Join(words, ", ")
}

// clusterTeam is this machine's side of the cluster.
type clusterTeam struct {
	api         *API
	info        ClusterInfo
	box         clusterSandbox
	checkpoints *Syncer
	copies      *copyStore  // nil: this machine keeps none
	restored    bool        // all that was stored is here, for machines that fetch nothing
	resumed     bool        // the cluster ran before
	files       []*jobFiles // large ones, which the machines pass on to each other
	waits       bool        // no command starts before all machines have theirs

	mu      sync.Mutex
	round   int   // the one that this machine joined
	named   int   // the newest that Krater spoke of
	over    bool  // no round follows
	closed  bool  // and that is because the cluster is over
	missing []int // whose links didn't come up when the command was to start
	stop    func(why string)
	joined  *joinAnswer // of this round
	mbps    int         // of the slowest of this machine's networks with others
	copy    *copyOrder
	keep    []int64
	stored  *int64 // as ClusterReply has them, of this round
	safe    *int64
	told    bool // Krater said it in this round, also that there is none
	cleared int  // the round in which the folder for a step from elsewhere was emptied

	carried   map[int]linkTotals // at the last heartbeat, for the links' speeds
	carriedAt time.Time

	zeros sync.Once // warnOfZeros
}

var (
	errPast       = errors.New("the machines of the cluster start again")
	errOver       = errors.New("the cluster is over")
	joinPause     = 3 * time.Second // variables for the tests
	clusterRetry  = 5 * time.Second
	clusterErrors = 10 * time.Second
)

// beat is what a heartbeat says about the links: nothing while there are none.
func (t *clusterTeam) beat() map[string]any {
	if t == nil {
		return nil
	}
	silent, up := t.box.Silent()
	carried := map[int]linkTotals{}
	if up {
		carried = t.box.Carried()
	}
	at := time.Now() // here: the look at the checkpoints below can take a while
	have := t.have(stepsSaid)
	t.mu.Lock()
	defer t.mu.Unlock()
	if !up {
		silent = t.missing
	}
	links := t.speeds(carried, at)
	if t.round == 0 || (!up && len(silent) == 0) {
		return nil
	}
	if len(links) > 0 {
		have["links"] = links
	}
	have["round"], have["silent"] = t.round, append([]int{}, silent...)
	return have
}

// warnOfZeros says once, in the job's log, that a step's folder has a name which isn't copied to other machines.
func (t *clusterTeam) warnOfZeros(done map[string]int64) {
	for name, n := range done {
		folder, _, _ := strings.Cut(name, "/")
		if folder == stepName(n) {
			continue
		}
		t.zeros.Do(func() {
			logf("the checkpoint %s isn't copied to another machine, only stored in Krater: write its number without zeros in front, %s",
				folder, stepName(n))
		})
		return
	}
}

const stepsSaid = 20 // the newest, in each heartbeat

// have is which finished checkpoints are where, as far as this machine knows.
func (t *clusterTeam) have(most int) map[string]any {
	done := doneFiles(t.checkpoints.files(), t.checkpoints.Dir)
	t.warnOfZeros(done)
	steps := stepsOf(done)
	out := map[string]any{"steps": steps[max(len(steps)-most, 0):]}
	if !t.info.Fetches {
		return out
	}
	t.mu.Lock()
	out["fetches"], out["keeps"] = !t.restored, t.copies != nil
	t.mu.Unlock()
	out["stored"], out["copies"] = t.checkpoints.storedSteps(most), map[int]map[int64]int{}
	if t.copies != nil {
		out["copies"] = t.copies.held()
	}
	return out
}

// heard takes a heartbeat's answer. The command stops when its round is past.
func (t *clusterTeam) heard(reply *Reply) {
	if t == nil || reply.Cluster == nil {
		return
	}
	t.mu.Lock()
	t.named = max(t.named, reply.Cluster.Round)
	if reply.Cluster.State == "over" {
		t.over, t.closed = true, true
	}
	if reply.Cluster.Round == t.round {
		t.copy, t.keep = reply.Cluster.Copy, reply.Cluster.Keep
		if t.keep != nil { // it is about the steps: after the command ended the last word stands
			t.stored, t.safe, t.told = reply.Cluster.Stored, reply.Cluster.Safe, true
		}
	}
	stop, why := t.stop, ""
	switch {
	case t.over:
		why = "the cluster is over: stopping the command"
	case t.round != 0 && t.named > t.round:
		why = "the machines of the cluster start again together: stopping the command"
	}
	t.mu.Unlock()
	if why != "" && stop != nil {
		stop(why)
	}
}

// running says how to stop the command, or with nil that none runs.
func (t *clusterTeam) running(stop func(why string)) {
	t.mu.Lock()
	t.stop = stop
	if stop != nil {
		t.missing = nil
	}
	past := t.over || t.named > t.round
	t.mu.Unlock()
	if stop != nil && past {
		stop("the machines of the cluster start again together: stopping the command")
	}
}

// mayGo is the checkpoints' Syncer.MayGo. What all have in storage stays until all have a newer step there. When storage
// is full, a step that is on two machines does too, or the newest ones would never have room. Once the cluster is
// over, each machine's last step is worth most. So it is without any step that all have, as when only one machine saves.
func (t *clusterTeam) mayGo(full bool) int64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	before := int64(-1)
	if t.stored != nil {
		before = *t.stored
	}
	if full && t.safe != nil {
		before = max(before, *t.safe)
	}
	if full && (t.closed || (t.told && t.stored == nil && t.safe == nil)) {
		before = math.MaxInt64
	}
	return before
}

func (t *clusterTeam) end(closed bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.over, t.closed = true, t.closed || closed
}

// leave is for when Krater wants the job stopped, or doesn't know this machine any more.
func (t *clusterTeam) leave() {
	t.end(false)
	t.mu.Lock()
	stop := t.stop
	t.mu.Unlock()
	if stop != nil {
		stop("Krater asked to stop the job")
	}
}

func (t *clusterTeam) isOver() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.over
}

// past says if Krater began a round after the one that this machine joined.
func (t *clusterTeam) past() bool {
	t.mu.Lock()
	defer t.mu.Unlock()
	return t.over || t.named > t.round
}

func (t *clusterTeam) missed(numbers []int) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.missing = numbers
}

// join waits until all machines are ready, for as long as that takes: Krater ends a cluster that doesn't come together.
func (t *clusterTeam) join(ctx context.Context) (*joinAnswer, error) {
	private, public, err := newLinkKey()
	if err != nil {
		return nil, err
	}
	addresses, err := t.addresses(ctx)
	if err != nil {
		return nil, err
	}
	t.mu.Lock()
	t.missing = nil
	t.restored = false // the job deleted steps since that are still stored, and the others may all fetch by now
	t.mu.Unlock()
	ready := -1
	for {
		if t.isOver() {
			return nil, errOver
		}
		var answer joinAnswer
		body := t.have(stepsMost)
		body["public_key"], body["addresses"] = public, addresses
		err := t.api.post(ctx, "/cluster/join", body, &answer)
		pause := joinPause
		var denied *ErrDenied
		switch {
		case ctx.Err() != nil:
			return nil, ctx.Err()
		case errors.As(err, &denied):
			return nil, err
		case errors.Is(err, errRejected):
			// Not the answer itself: it could quote what was sent.
			return nil, errors.New("Krater refused this machine's place in the cluster")
		case err != nil:
			logf("can't ask Krater for the other machines: %v", err)
			pause = clusterErrors
		case answer.State == "over":
			t.end(true)
			return nil, errOver
		case answer.State == "ready":
			plan := &clusterPlan{Number: t.info.Number, Machines: t.info.Machines, Private: private, Peers: answer.Peers}
			if err := plan.check(); err != nil {
				return nil, err
			}
			t.mu.Lock()
			t.round, t.named = answer.Round, max(t.named, answer.Round)
			t.joined, t.copy, t.keep, t.stored, t.safe, t.told = &answer, nil, nil, nil, nil, false
			t.mbps = slowest(inUse(addresses, plan.Peers))
			t.mu.Unlock()
			t.box.Join(plan)
			return &answer, nil
		case answer.State == "restore" && !t.restored:
			logf("getting this machine's checkpoints from storage: not all machines of the cluster can copy them")
			if err := retry(ctx, checkpointRestoreWindow, func() error { return t.checkpoints.RestoreSteps(ctx, nil) }); err != nil {
				return nil, err
			}
			t.mu.Lock()
			t.restored = true
			t.mu.Unlock()
			pause = 0
		case answer.Ready != ready:
			ready = answer.Ready
			logf("machine %d of %d is ready; %d are", t.info.Number, t.info.Machines, ready)
		}
		if !waitFor(ctx, pause) {
			return nil, ctx.Err()
		}
	}
}

// errNoNetwork: this machine has no address that the others could use, or none now.
var errNoNetwork = errors.New("this machine has no address in a network with others")

var networkPatience = 2 * time.Minute // a variable for the tests

// addresses are this machine's own. A card whose cable or switch was away has none for a while, and that is when a new
// round begins.
func (t *clusterTeam) addresses(ctx context.Context) ([]localAddress, error) {
	said := false
	for end := time.Now().Add(networkPatience); ; {
		found, err := t.box.Addresses()
		if err != nil || len(found) > 0 {
			return found, err
		}
		if t.isOver() {
			return nil, errOver
		}
		if time.Now().After(end) {
			return nil, errNoNetwork
		}
		if !said {
			said = true
			logf("%v. Trying again for %s", errNoNetwork, networkPatience)
		}
		if !waitFor(ctx, joinPause) {
			return nil, ctx.Err()
		}
	}
}

// errNoCluster: this machine can't take its place among the others, and never will.
var errNoCluster = errors.New("this machine can't join the others")

// runRounds runs the command with the other machines, again after each loss, until Krater says that the cluster is over
// or this machine is stopped. It returns the last exit code.
func runRounds(ctx context.Context, team *clusterTeam, stops *stopWatch, env []string,
	command func([]string, func(func(string))) (int, error), smokeStopped func() bool) (int, error) {
	code := 0
	for {
		joined, err := team.join(ctx)
		if err == nil {
			err = team.rewind(ctx, joined)
		}
		var denied *ErrDenied
		switch {
		case errors.Is(err, errOver) || errors.As(err, &denied):
			return code, nil
		case errors.Is(err, errNoNetwork) && (team.resumed || team.joined != nil):
			return SetupFailed, err // the others go on with another machine
		case err != nil && ctx.Err() == nil:
			return SetupFailed, fmt.Errorf("%w: %w", errNoCluster, err)
		case err != nil:
			return code, err
		}
		if joined.Restarts > 0 {
			logf("all %d machines are ready again", team.info.Machines)
		} else {
			logf("all %d machines are ready", team.info.Machines)
		}
		ran := false
		for !team.past() {
			began := time.Now()
			code, err = command(team.env(env, joined), func(stop func(string)) { team.running(stop) })
			team.running(nil)
			var away errPeers
			if err == nil {
				ran = true
				break
			}
			if errors.Is(err, errPast) {
				continue
			}
			if errors.Is(err, errNoCluster) {
				why := strings.TrimPrefix(err.Error(), errUnsafe.Error()+": ") // the sandbox had no part in it
				return SetupFailed, fmt.Errorf("%w: %s", errNoCluster, strings.TrimPrefix(why, errNoCluster.Error()+": "))
			}
			if !errors.As(err, &away) && !(errors.Is(err, errNoRelay) && joined.Restarts > 0) {
				return code, err
			}
			// Another machine may start later than this one, or be the one with the fault: Krater hears which of them
			// don't answer from all, and decides.
			logf("the command can't start yet: %v", err)
			team.missed(away.Numbers)
			if !waitFor(ctx, max(clusterRetry-time.Since(began), time.Second)) {
				return code, ctx.Err()
			}
		}
		if stops.request() != nil && stops.request().Interrupted {
			return code, nil // this machine is taken back
		}
		stops.again()
		if !ran || team.past() {
			if team.isOver() {
				return code, nil
			}
			continue
		}
		if smokeStopped() {
			code = 0 // it ran its time
		}
		logf("the command on this machine ended with code %d", code)
		again, err := team.ended(ctx, code)
		if err != nil && !errors.As(err, &denied) && ctx.Err() == nil {
			return code, err
		}
		if !again || ctx.Err() != nil {
			return code, nil
		}
	}
}

// ended tells Krater how the command ended in this round, and waits until it is clear what that means for all: again
// with the others, or the end. The links are down meanwhile.
func (t *clusterTeam) ended(ctx context.Context, code int) (again bool, err error) {
	t.mu.Lock()
	round := t.round
	t.mu.Unlock()
	said := false
	for {
		if t.isOver() {
			return false, nil
		}
		var answer joinAnswer
		err := t.api.post(ctx, "/cluster/ended", map[string]any{"round": round, "exit_code": code}, &answer)
		var denied *ErrDenied
		switch {
		case ctx.Err() != nil:
			return false, ctx.Err()
		case errors.As(err, &denied) || errors.Is(err, errRejected):
			return false, err
		case err != nil:
			logf("can't tell Krater that the command ended: %v", err)
		case answer.State == "over":
			t.end(true)
			return false, nil
		case answer.State == "again":
			return true, nil
		case !said:
			said = true
			logf("waiting for the other machines")
		}
		if !waitFor(ctx, clusterRetry) {
			return false, ctx.Err()
		}
	}
}

// env is what a cluster's command gets besides what every command does.
func (t *clusterTeam) env(env []string, joined *joinAnswer) []string {
	out := append(slices.Clone(env),
		fmt.Sprintf("KRATER_MACHINE=%d", t.info.Number),
		fmt.Sprintf("KRATER_NODE_COUNT=%d", t.info.Machines),
		fmt.Sprintf("KRATER_NODE_RANK=%d", t.info.Number-1),
		"KRATER_MASTER_ADDR="+clusterAddress(1).String(),
		fmt.Sprintf("KRATER_MASTER_PORT=%d", clusterPort),
	)
	if joined.Restarts > 0 {
		out = append(slices.DeleteFunc(out, func(e string) bool { return strings.HasPrefix(e, "KRATER_RESUMED=") }), "KRATER_RESUMED=1")
	}
	if joined.ResumeStep != nil {
		out = append(out, fmt.Sprintf("KRATER_RESUME_STEP=%d", *joined.ResumeStep))
	}
	// Libraries that look for a network by themselves would take the way to the internet.
	for _, name := range []string{"NCCL_SOCKET_IFNAME", "GLOO_SOCKET_IFNAME"} {
		if !hasEnv(out, name) {
			out = append(out, name+"="+clusterLink)
		}
	}
	// torchrun takes the default of each option --a-b from PET_A_B, so `torchrun train.py` works with none. What the
	// command or the job's own variables say comes first. MASTER_* are for programs that torchrun doesn't start.
	for _, each := range [][2]string{
		{"PET_NNODES", strconv.Itoa(t.info.Machines)},
		{"PET_NODE_RANK", strconv.Itoa(t.info.Number - 1)},
		{"PET_NPROC_PER_NODE", "auto"}, // a process for each GPU
		{"PET_MASTER_ADDR", clusterAddress(1).String()},
		{"PET_MASTER_PORT", strconv.Itoa(clusterPort)},
		{"MASTER_ADDR", clusterAddress(1).String()},
		{"MASTER_PORT", strconv.Itoa(clusterPort)},
	} {
		if !hasEnv(out, each[0]) {
			out = append(out, each[0]+"="+each[1])
		}
	}
	return out
}

const stepsMost = 1000 // as many as Krater takes

// stepOf is the number of the folder step-<n> that a checkpoint's file is in.
func stepOf(name string) (step int64, file string, ok bool) {
	folder, file, inside := strings.Cut(name, "/")
	number, named := strings.CutPrefix(folder, "step-")
	n, err := strconv.ParseInt(number, 10, 64)
	digits := strings.Trim(number, "0123456789") == "" // not +5 or -0: Krater doesn't take them for steps
	return n, file, inside && named && digits && err == nil && n < 1<<62
}

// doneFiles are the files step-<n>/DONE in the checkpoints, by name, with their step. A job writes one when the rest of
// its folder is written.
func doneFiles(files tree, dir string) map[string]int64 {
	found := map[string]int64{}
	_ = files.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil // one that can't be read isn't finished
		}
		rel, _ := filepath.Rel(dir, path)
		rel = filepath.ToSlash(rel)
		if d.IsDir() {
			if rel != "." && (strings.Contains(rel, "/") || !strings.HasPrefix(rel, "step-")) {
				return fs.SkipDir
			}
			return nil
		}
		if n, file, ok := stepOf(rel); ok && file == stepDone && d.Type().IsRegular() {
			found[rel] = n
		}
		return nil
	})
	return found
}

// finishedSteps are the steps with a DONE. After a loss, machines have different ones; Krater finds the newest that all
// have.
func finishedSteps(files tree, dir string) []int64 { return stepsOf(doneFiles(files, dir)) }

func stepsOf(done map[string]int64) []int64 {
	steps := []int64{}
	for _, n := range done {
		steps = append(steps, n)
	}
	slices.Sort(steps)
	steps = slices.Compact(steps)
	return steps[max(len(steps)-stepsMost, 0):]
}

// stepFolders are the folders step-<n> in the checkpoints, by name, whatever is in them.
func stepFolders(files tree, dir string) map[string]int64 {
	found := map[string]int64{}
	_ = files.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if rel, _ := filepath.Rel(dir, path); d != nil && d.IsDir() && rel != "." {
			if n, _, ok := stepOf(rel + "/"); ok {
				found[rel] = n
			}
			return fs.SkipDir
		}
		return nil
	})
	return found
}

// rewind removes every step after the one that the machines go on from, before the command starts: their folders here,
// and their DONE in storage. Such a step is of a run that was given up. The command writes it again, and until all
// machines have, the old one of one machine and the new one of another would pass for the same checkpoint. Its other files
// would pass for part of the new one. Without a step to go on from, only the DONEs go: a job of which not every machine
// writes one never has a common step, and what its folders hold may be all of its work.
func (t *clusterTeam) rewind(ctx context.Context, joined *joinAnswer) error {
	given := func(n int64) bool { return joined.ResumeStep == nil || n > *joined.ResumeStep }
	s := t.checkpoints
	if t.copies != nil {
		t.copies.Rewind(joined.ResumeStep)
	}
	done := doneFiles(s.files(), s.Dir)
	goes := done
	if joined.ResumeStep != nil {
		goes = stepFolders(s.files(), s.Dir)
	}
	for name, n := range goes {
		if !given(n) {
			continue
		}
		if err := s.files().RemoveAll(filepath.Join(s.Dir, filepath.FromSlash(name))); err != nil {
			return fmt.Errorf("setting an old checkpoint aside: %w", err)
		}
	}
	s.dones.Lock() // one that was going up is up now, and the list below has it
	s.dones.Unlock()
	for !t.past() {
		stored, err := s.API.List(ctx, s.Area)
		if err == nil {
			var names []string
			for _, f := range stored {
				if n, file, ok := stepOf(f.Name); ok && file == stepDone && given(n) {
					names = append(names, f.Name)
				}
			}
			err = s.deleteStored(ctx, names)
		}
		var denied *ErrDenied
		switch {
		case err == nil:
			return nil
		case ctx.Err() != nil:
			return ctx.Err()
		case errors.As(err, &denied) || errors.Is(err, errRejected):
			return err
		}
		logf("can't set old checkpoints aside in storage: %v", oneLine(err))
		if !waitFor(ctx, clusterRetry) {
			return ctx.Err()
		}
	}
	return nil // the next round does it
}

// stepDone is uploaded after the rest of its folder (Syncer.Push), so that what is stored is finished too.
const stepDone = "DONE"

func newLinkKey() (private, public string, err error) {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return "", "", err
	}
	raw[0] &= 248 // as `wg genkey` does
	raw[31] = raw[31]&127 | 64
	private = base64.StdEncoding.EncodeToString(raw)
	public, err = relayPublic(private)
	return private, public, err
}

// waitFor says false when ctx ended first.
func waitFor(ctx context.Context, d time.Duration) bool {
	select {
	case <-ctx.Done():
		return false
	case <-time.After(d):
		return true
	}
}
