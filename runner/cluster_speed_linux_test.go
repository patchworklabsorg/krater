package main

import (
	"fmt"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
	"unsafe"
)

// inside runs fn on a thread in the network namespace `name` of `ip netns`.
func inside(name string, fn func() error) error {
	done := make(chan error)
	go func() {
		runtime.LockOSThread() // and never unlocked: the thread ends with its namespace
		f, err := os.Open("/run/netns/" + name)
		if err == nil {
			if _, _, e := syscall.RawSyscall(308, f.Fd(), syscall.CLONE_NEWNET, 0); e != 0 { // setns, on amd64
				err = e
			}
		}
		if err == nil {
			err = fn()
		}
		done <- err
	}()
	return <-done
}

// TestTheSpeedOfAClustersLinks measures the way between two machines' jobs on this one: both WireGuard links, and the
// runners' copying between them. It needs root in a namespace of its own (docs/compute/clusters.md "Testing").
func TestTheSpeedOfAClustersLinks(t *testing.T) {
	if os.Getenv("KRATER_TEST_LINKS") == "" || runtime.GOARCH != "amd64" {
		t.Skip("KRATER_TEST_LINKS isn't set")
	}
	sh := func(line string) {
		t.Helper()
		if out, err := exec.Command("sh", "-c", line).CombinedOutput(); err != nil {
			t.Fatalf("%s: %v: %s", line, err, out)
		}
	}
	plans := []*clusterPlan{aPlan(2), aPlan(2)}
	for i, p := range plans {
		other := plans[1-i]
		public, err := relayPublic(other.Private)
		must(t, err)
		p.Number = i + 1
		p.Peers[0] = clusterPeer{Number: 2 - i, PublicKey: public, Local: fmt.Sprintf("127.0.1.%d", i+1), Remote: fmt.Sprintf("127.0.1.%d", 2-i)}
	}
	for i, p := range plans {
		a, b := fmt.Sprintf("speed-a%d", i), fmt.Sprintf("speed-b%d", i)
		sh(fmt.Sprintf("ip netns add %s; ip netns add %s; ip -n %s link set lo up; ip -n %s link set lo up; ip -n %s link add krater1 netns %s type wireguard", a, b, a, b, a, b))
		t.Cleanup(func() { sh(fmt.Sprintf("ip netns del %s; ip netns del %s", a, b)) })
		stage := &stageCluster{WireGuard: p.config(), Address: clusterAddress(p.Number).String()}
		var inner int
		must(t, inside(a, func() (err error) {
			inner, err = loopbackSocket(outsideClusterPort+p.Peers[0].Number, insideClusterPort)
			return err
		}))
		must(t, inside(b, stage.enter))
		outer, err := p.connectPeers()
		must(t, err)
		link := startPeerLink(p.Peers[0].Number, inner, outer[0], &linkBytes{})
		t.Cleanup(link.Close)
	}
	time.Sleep(2 * time.Second)
	for _, streams := range []int{1, 4} {
		listener := -1
		must(t, inside("speed-b0", func() (err error) {
			if listener, err = syscall.Socket(syscall.AF_INET, syscall.SOCK_STREAM, 0); err == nil {
				_ = syscall.SetsockoptInt(listener, syscall.SOL_SOCKET, syscall.SO_REUSEADDR, 1)
				err = syscall.Bind(listener, &syscall.SockaddrInet4{Port: 5000 + streams, Addr: clusterAddress(1).As4()})
			}
			if err == nil {
				err = syscall.Listen(listener, 8)
			}
			return err
		}))
		counts := make(chan int64, streams)
		const seconds = 5
		for range streams {
			var from int
			must(t, inside("speed-b1", func() (err error) { from, err = syscall.Socket(syscall.AF_INET, syscall.SOCK_STREAM, 0); return err }))
			must(t, syscall.Connect(from, &syscall.SockaddrInet4{Port: 5000 + streams, Addr: clusterAddress(1).As4()}))
			to, _, err := syscall.Accept(listener)
			must(t, err)
			go func() {
				data := make([]byte, 1<<18)
				for {
					if _, err := syscall.Write(from, data); err != nil {
						return
					}
				}
			}()
			go func() {
				data, got := make([]byte, 1<<18), int64(0)
				for end := time.Now().Add(seconds * time.Second); time.Now().Before(end); {
					n, err := syscall.Read(to, data)
					if n <= 0 || err != nil {
						break
					}
					got += int64(n)
				}
				_ = syscall.Shutdown(to, syscall.SHUT_RDWR)
				syscall.Close(to)
				counts <- got
			}()
		}
		var sum int64
		for range streams {
			sum += <-counts
		}
		syscall.Close(listener)
		mbps := sum * 8 / 1e6 / seconds
		stat, _ := exec.Command("sh", "-c", "ip netns exec speed-b1 cat /proc/net/netstat | awk 'NR%2==1{split($0,h)} NR%2==0{for(i=1;i<=NF;i++) if(h[i]~/TCPFastRetrans|TCPTimeouts|TCPLostRetransmit/) print h[i], $i}'").Output()
		t.Logf("%d streams: %d Mb/s; %s", streams, mbps, strings.Join(strings.Fields(string(stat)), " "))
	}
}

// TestTheSpeedOfTheRunnersCopying is the same way without WireGuard, whose speed is the kernel's: full packets through
// the copying at both ends.
func TestTheSpeedOfTheRunnersCopying(t *testing.T) {
	if os.Getenv("KRATER_TEST_LINKS") == "" {
		t.Skip("KRATER_TEST_LINKS isn't set")
	}
	pair := func(a, b int) (int, int) {
		x, err := loopbackSocket(a, b)
		must(t, err)
		y, err := loopbackSocket(b, a)
		must(t, err)
		return x, y
	}
	source, in := pair(23001, 23002)
	between, across := pair(23003, 23004)
	out, sink := pair(23005, 23006)
	first, second := startPeerLink(1, in, between, &linkBytes{}), startPeerLink(2, across, out, &linkBytes{})
	defer first.Close()
	defer second.Close()
	_ = syscall.SetsockoptTimeval(sink, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Usec: 300_000})

	const size, seconds = 1452, 4
	var sent, got atomic.Int64
	end := time.Now().Add(seconds * time.Second)
	batch := func(fd int, call uintptr, flags uintptr, count *atomic.Int64) {
		runtime.LockOSThread()
		defer runtime.UnlockOSThread()
		data, parts, messages := make([]byte, 64*size), make([]syscall.Iovec, 64), make([]mmsghdr, 64)
		for i := range messages {
			parts[i] = syscall.Iovec{Base: &data[i*size], Len: size}
			messages[i].header.Iov, messages[i].header.Iovlen = &parts[i], 1
		}
		for time.Now().Before(end) {
			// No more on the way than TCP would have.
			if call == sendmmsg && sent.Load()-got.Load() > 128 && time.Since(end.Add(-seconds*time.Second)) > 0 {
				runtime.Gosched()
				if sent.Load()-got.Load() > 4096 { // lost ones never come
					sent.Store(got.Load())
				}
				time.Sleep(5 * time.Microsecond)
				sent.Add(-1)
				continue
			}
			n, _, e := syscall.Syscall6(call, uintptr(fd), uintptr(unsafe.Pointer(&messages[0])), 32, flags, 0, 0)
			if e == 0 {
				count.Add(int64(n))
			}
		}
	}
	var both sync.WaitGroup
	both.Add(2)
	go func() { defer both.Done(); batch(source, sendmmsg, 0, &sent) }()
	go func() { defer both.Done(); batch(sink, syscall.SYS_RECVMMSG, 0x10000, &got) }()
	both.Wait()
	mbps := got.Load() * size * 8 / 1e6 / seconds
	t.Logf("%d Mb/s, %d packets a second", mbps, got.Load()/seconds)
	if mbps < 1000 {
		t.Error("slower than a 1 Gb/s network")
	}
}
