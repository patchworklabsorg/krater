package main

import (
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

// fakeTable: `remove` says for each entry what the kernel would.
type fakeTable struct {
	mu      sync.Mutex
	entries []entry
	onList  func(f *fakeTable)
	answer  func(f *fakeTable, e entry) error
	busy    atomic.Int32
	crowded atomic.Bool
}

func (f *fakeTable) list(keep func(entry) bool) ([]entry, error) {
	if f.busy.Add(1) > 1 {
		f.crowded.Store(true)
	}
	defer f.busy.Add(-1)
	time.Sleep(time.Millisecond)
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.onList != nil {
		f.onList(f)
	}
	var out []entry
	for _, e := range f.entries {
		if keep(e) {
			out = append(out, e)
		}
	}
	return out, nil
}

func (f *fakeTable) drop(e entry) {
	f.entries = slices.DeleteFunc(f.entries, func(x entry) bool { return x.id == e.id })
}

func (f *fakeTable) remove(e entry) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.answer != nil {
		return f.answer(f, e)
	}
	f.drop(e)
	return nil
}

func some(from string, n int) (out []entry) {
	for i := range n {
		out = append(out, entry{from: from, to: "45.0.0.9", fromPort: uint16(20000 + i), id: fmt.Sprint(from, i)})
	}
	return out
}

func TestAConnectionThatEndsMeanwhileIsNoError(t *testing.T) {
	f := &fakeTable{entries: append(some("198.18.0.2", 50), some("198.18.0.3", 2)...)}
	f.answer = func(f *fakeTable, e entry) error { f.drop(e); return syscall.ENOENT }
	if err := forget(f, "slot-1", ofSlot("198.18.0.2")); err != nil {
		t.Error(err)
	}
	if len(f.entries) != 2 {
		t.Errorf("%d entries are left, not the other slot's 2", len(f.entries))
	}
}

func TestForgettingGoesOnUntilNothingIsLeft(t *testing.T) {
	f, late := &fakeTable{entries: some("198.18.0.2", 3)}, 3
	f.onList = func(f *fakeTable) { // three that come while the others go
		if late > 0 {
			late--
			f.entries = append(f.entries, entry{from: "198.18.0.2", id: fmt.Sprint("late", late)})
		}
	}
	if err := forget(f, "slot-1", ofSlot("198.18.0.2")); err != nil || len(f.entries) != 0 {
		t.Errorf("%v, and %d are left", err, len(f.entries))
	}
	// A slot that never stops making new ones can't end the relay for the others.
	n := 0
	f.onList = func(f *fakeTable) {
		n++
		f.entries = append(f.entries, entry{from: "198.18.0.2", id: fmt.Sprint("new", n)})
	}
	if err := forget(f, "slot-1", ofSlot("198.18.0.2")); err != nil {
		t.Error(err)
	}
}

func TestAConnectionThatStaysIsAnError(t *testing.T) {
	f := &fakeTable{entries: some("198.18.0.2", 3), answer: func(*fakeTable, entry) error { return nil }}
	if err := forget(f, "slot-1", ofSlot("198.18.0.2")); err == nil {
		t.Error("they are all still there")
	}
	f.answer = func(*fakeTable, entry) error { return syscall.EPERM }
	if err := forget(f, "slot-1", ofSlot("198.18.0.2")); !errors.Is(err, syscall.EPERM) {
		t.Error(err)
	}
}

func TestOneForgetAtATime(t *testing.T) {
	f := &fakeTable{entries: some("198.18.0.2", 5)}
	var all sync.WaitGroup
	for range 5 {
		all.Go(func() { _ = forget(f, "slot-1", ofSlot("198.18.0.2")) })
	}
	all.Wait()
	if f.crowded.Load() {
		t.Error("two at once")
	}
}

func TestAHelloDoesntEndItself(t *testing.T) {
	if ofSlot("198.18.0.2")(entry{from: "198.18.0.2", to: jobSide}) {
		t.Error("a hello counts as a connection of the slot's")
	}
}

func TestTheHostEndsOneSlotsConnectionsOnly(t *testing.T) {
	c := good()
	f := &fakeTable{}
	f.entries = []entry{{from: insideAddress, fromPort: 16384, id: "one"}, {from: insideAddress, fromPort: 24575, id: "one, the last"},
		{from: insideAddress, fromPort: 24576, id: "two"}, {from: "192.168.1.5", fromPort: 16400, id: "the host's own"}}
	folder, err := os.MkdirTemp("", "k") // a socket's path must be short
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(folder)
	*hostSocket = filepath.Join(folder, "s")
	l, err := net.Listen("unix", *hostSocket)
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	go func() { _ = c.serveHost(l, f) }()
	for _, bad := range []string{"slot-3", "", "slot-1 slot-2", strings.Repeat("x", 1000)} {
		if askHost(bad) == nil {
			t.Errorf("%.20q got an ok", bad)
		}
	}
	if len(f.entries) != 4 {
		t.Fatal("a slot that doesn't exist ended something")
	}
	if err := askHost("slot-1"); err != nil {
		t.Fatal(err)
	}
	var left []string
	for _, e := range f.entries {
		left = append(left, e.id)
	}
	if !slices.Equal(left, []string{"two", "the host's own"}) {
		t.Errorf("left: %v", left)
	}
	f.answer = func(*fakeTable, entry) error { return nil } // it doesn't go: no ok
	if askHost("slot-2") == nil {
		t.Error("an ok for connections that stay")
	}
	l.Close()
	if askHost("slot-1") == nil {
		t.Error("an ok from nobody")
	}
}

// fakeTools puts shell scripts in place of the programs that `down` runs, and returns what was run.
func fakeTools(t *testing.T, scripts map[string]string) func() string {
	folder := t.TempDir()
	for _, name := range []string{"ip", "iptables", "nft"} {
		text := "#!/bin/sh\necho " + name + " \"$@\" >>" + folder + "/ran\ncd " + folder + "\n" + scripts[name] + "\n"
		if err := os.WriteFile(filepath.Join(folder, name), []byte(text), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	t.Setenv("PATH", folder+":"+os.Getenv("PATH"))
	return func() string { data, _ := os.ReadFile(folder + "/ran"); return string(data) }
}

func TestALinkThatTheKernelTookAwayIsNoError(t *testing.T) {
	// `show` finds it, and before `del` the kernel removed it.
	ran := fakeTools(t, map[string]string{"ip": `case "$2" in show) [ ! -e gone-$3 ];; del) touch gone-$3; echo "Cannot find device" >&2; exit 1;; esac`})
	if err := down(); err != nil {
		t.Error(err)
	}
	for _, want := range []string{"link del krater-up", "link del krater-relay", "nft -f -"} {
		if !strings.Contains(ran(), want) {
			t.Errorf("no %q", want)
		}
	}
}

func TestACleanupThatFailsDoesTheRestAndKeepsTheRules(t *testing.T) {
	rule := `-A FORWARD -i krater-up -o eth0 -m comment --comment krater-up -j ACCEPT`
	ran := fakeTools(t, map[string]string{"ip": `case "$2" in del) echo "Operation not permitted" >&2; exit 1;; esac`,
		"iptables": `case "$*" in *-S*) echo "` + rule + `"; echo "` + strings.Replace(rule, "eth0", "eth1", 1) + `";; *) echo no >&2; exit 1;; esac`})
	err := down()
	if err == nil || strings.Count(err.Error(), "Operation not permitted") != 2 || strings.Count(err.Error(), "iptables -w -D") != 2 {
		t.Errorf("got %v", err)
	}
	if strings.Contains(ran(), "nft") {
		t.Error("the link is there and its rules went")
	}
}

func TestResumeGivesALogThatIsFullMoreRoom(t *testing.T) {
	w, cut := watching(t)
	size := func(one, two int64) map[string]int64 { return map[string]int64{"slot-1": one, "slot-2": two} }
	again := func() {
		t.Helper()
		if err := resume(0); err != nil {
			t.Fatal(err)
		}
		w.s, _ = readState()
		*cut = nil
	}
	_ = w.count(noon, nil, size(mb+1, 0), plenty)
	again()
	if err := w.count(noon, nil, size(mb+2, 0), plenty); err != nil || len(*cut) != 0 {
		t.Errorf("the next count after resume: %v, %v", *cut, err)
	}
	_ = w.count(noon, nil, size(0, mb+1), plenty)
	if !slices.Equal(*cut, []string{"slot-2"}) {
		t.Errorf("the other slot got room too: %v", *cut)
	}
	// The allowance has an end, and goes when the old days are deleted.
	again()
	_ = w.count(noon, nil, size(0, mb-1), plenty)
	_ = w.count(noon, nil, size(0, mb+1), plenty)
	if !slices.Equal(*cut, []string{"slot-2"}) {
		t.Errorf("an allowance stays for good: %v", *cut)
	}
	// All together may have 2 MB.
	w, cut = watching(t)
	if err := w.count(noon, nil, size(mb, mb+1), plenty); !errors.Is(err, errStopped) {
		t.Fatal(err)
	}
	again()
	if err := w.count(noon, nil, size(mb, mb+2), plenty); err != nil || len(*cut) != 0 {
		t.Errorf("the next count after resume: %v, %v", *cut, err)
	}
	if err := w.count(noon, nil, size(mb, mb+2), 99*mb); !errors.Is(err, errStopped) {
		t.Errorf("an allowance for the log fills the disk: %v", err)
	}
}

func TestASecondCutHidesNoFirstOne(t *testing.T) {
	w, _ := watching(t)
	file := ""
	w.alert = func(_, all string) { file = all }
	_ = w.count(noon, map[string]counter{"refused-slot-1": {Packets: 10_000}, "refused-slot-2": {Packets: 10_000}}, nil, plenty)
	if strings.Count(file, "\n") != 2 || !strings.Contains(file, "slot-1 is cut off") || !strings.Contains(file, "slot-2 is cut off") {
		t.Errorf("%q", file)
	}
	_ = w.stop("because")
	if strings.Count(file, "\n") != 3 || !strings.HasPrefix(file, "the relay stops: because\n") {
		t.Errorf("%q", file)
	}
}

// This looks at the machine's real table, where it may.
func TestTheKernelsListCanBeRead(t *testing.T) {
	_, err := kernelTable{}.list(func(entry) bool { return true })
	if errors.Is(err, syscall.EPERM) || errors.Is(err, syscall.EPROTONOSUPPORT) || errors.Is(err, syscall.EINVAL) {
		t.Skip("not as this user: ", err)
	}
	if err != nil {
		t.Error(err)
	}
}

// A slot can make ending its connections fail, so that must cost only the slot itself.
func TestAHelloThatFailsHasNoAnswerAndEndsNothing(t *testing.T) {
	socket, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	job, err := net.Dial("udp4", socket.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer job.Close()
	results := [][2]error{{nil, errors.New("1 connections don't end")}, {errors.New("the host's side is away"), nil}, {nil, nil}}
	n := 0
	ended := make(chan error, 1)
	go func() {
		ended <- answerHellos(socket, map[string]Peer{"127.0.0.1": {Name: "slot-1"}}, func(s string) bool { return s == "45.77.0.0/24" }, func(Peer) (error, error) {
			n++
			return results[n-1][0], results[n-1][1]
		})
	}()
	buffer := make([]byte, 64)
	for i, r := range results {
		if _, err := job.Write([]byte(helloText)); err != nil {
			t.Fatal(err)
		}
		_ = job.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
		if _, err := job.Read(buffer); (err == nil) != (r == [2]error{}) {
			t.Errorf("hello %d, after %v: %v", i, r, err)
		}
	}
	if _, err := job.Write([]byte(helloText + "\n45.77.0.0/24\n46.1.0.0/16")); err != nil {
		t.Fatal(err)
	}
	_ = job.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
	if got, _ := job.Read(buffer); string(buffer[:got]) != openText || n != len(results) {
		t.Errorf("a site's network that isn't blocked: %q, and %d ends", buffer[:got], n)
	}
	socket.Close()
	if err := <-ended; !errors.Is(err, net.ErrClosed) {
		t.Errorf("it ended with %v", err)
	}
}

// One slot's end takes long, and its hellos don't stop: the other slot has its answer at once all the same.
func TestASlotThatSaysHelloAllTheTimeHoldsNobodyUp(t *testing.T) {
	socket, err := net.ListenPacket("udp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer socket.Close()
	from := func(address string) net.Conn {
		d := net.Dialer{LocalAddr: &net.UDPAddr{IP: net.ParseIP(address)}}
		c, err := d.Dial("udp4", socket.LocalAddr().String())
		if err != nil {
			t.Skip("this computer has no second address on loopback: ", err)
		}
		t.Cleanup(func() { c.Close() })
		return c
	}
	busy, other := from("127.0.0.1"), from("127.0.0.2")
	release := make(chan struct{})
	var atOnce, most, ends atomic.Int32
	go func() {
		_ = answerHellos(socket, map[string]Peer{"127.0.0.1": {Name: "slot-1"}, "127.0.0.2": {Name: "slot-2"}}, func(string) bool { return true }, func(p Peer) (error, error) {
			if p.Name == "slot-1" {
				ends.Add(1)
				most.Store(max(most.Load(), atOnce.Add(1)))
				<-release
				atOnce.Add(-1)
			}
			return nil, nil
		})
	}()
	for range 200 {
		_, _ = busy.Write([]byte(helloText))
	}
	buffer := make([]byte, 64)
	for i := range 3 {
		_, _ = other.Write([]byte(helloText))
		_ = other.SetReadDeadline(time.Now().Add(2 * time.Second))
		if n, err := other.Read(buffer); err != nil || string(buffer[:n]) != readyText {
			t.Fatalf("the other slot's hello %d: %q, %v", i, buffer[:n], err)
		}
	}
	close(release)
	_ = busy.SetReadDeadline(time.Now().Add(2 * time.Second))
	if _, err := busy.Read(buffer); err != nil {
		t.Errorf("the busy slot has no answer when its connections have ended: %v", err)
	}
	time.Sleep(200 * time.Millisecond)
	if most.Load() != 1 || ends.Load() > 3 {
		t.Errorf("%d ends of one slot at once, and %d for hellos that nobody waits for", most.Load(), ends.Load())
	}
}

// The host's side: one slot's table that doesn't get empty doesn't keep the others waiting.
func TestTheHostsSideAnswersSlotsBesideEachOther(t *testing.T) {
	c := good()
	folder, err := os.MkdirTemp("", "k")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(folder)
	*hostSocket = filepath.Join(folder, "s")
	l, err := net.Listen("unix", *hostSocket)
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	slow := slowTable{started: make(chan struct{}), release: make(chan struct{})}
	go func() { _ = c.serveHost(l, slow) }()
	first := make(chan error, 1)
	go func() { first <- askHost("slot-1") }()
	<-slow.started
	begin := time.Now()
	if err := askHost("slot-2"); err != nil || time.Since(begin) > 2*time.Second {
		t.Errorf("slot 2 after %s: %v", time.Since(begin), err)
	}
	close(slow.release)
	if err := <-first; err != nil {
		t.Error(err)
	}
}

// slowTable takes its time for the first slot's connections.
type slowTable struct{ started, release chan struct{} }

func (s slowTable) list(keep func(entry) bool) ([]entry, error) {
	if keep(entry{from: insideAddress, fromPort: firstPort}) {
		close(s.started)
		<-s.release
	}
	return nil, nil
}

func (slowTable) remove(entry) error { return nil }
