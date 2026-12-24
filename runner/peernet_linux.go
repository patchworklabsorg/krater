package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"sync"
	"syscall"
	"time"
	"unsafe"
)

const (
	soMark         = 36
	tcpUserTimeout = 18
)

// runnerSocketsInside opens the runner's sockets in this thread's network: one that listens, some to connect with, and
// last the one for signs of life.
// A socket stays in the network that it was made in, whichever process has it.
func runnerSocketsInside(number int) (sockets []int, err error) {
	defer func() {
		if err != nil {
			closeAll(sockets)
			sockets = nil
		}
	}()
	for i := range 1 + runnerSockets {
		fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
		if err != nil {
			return sockets, err
		}
		sockets = append(sockets, fd)
		if err := syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, soMark, runnerMark); err != nil {
			return sockets, fmt.Errorf("can't mark the runner's sockets: %w", err)
		}
		// A machine that lost its power says nothing: without this a connection to it hangs for a quarter of an hour.
		_ = syscall.SetsockoptInt(fd, syscall.IPPROTO_TCP, tcpUserTimeout, 30_000)
		if i > 0 {
			continue
		}
		err = syscall.Bind(fd, &syscall.SockaddrInet4{Port: runnerPort, Addr: clusterAddress(number).As4()})
		if err == nil {
			err = syscall.Listen(fd, 32)
		}
		if err != nil {
			return sockets, err
		}
	}
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return sockets, err
	}
	return append(sockets, fd), nil
}

// giveSignsOfLife sends each of the other machines a byte every few seconds, until `stop`. Then it closes the socket.
//
// WireGuard's own keepalives don't do for that. Each packet that comes in puts off the next keepalive as one that goes out
// does, and nobody answers one. So on a link where the job sends nothing, one end sends them all, and hears nothing
// itself: it would call a machine gone that is there. This is a packet like the job's, and both ends send it.
func giveSignsOfLife(fd int, to []int, stop <-chan struct{}) {
	defer syscall.Close(fd)
	tick := time.NewTicker(clusterKeepalive)
	defer tick.Stop()
	for {
		for _, machine := range to {
			// Nothing listens there, and what a full queue loses comes again.
			_ = syscall.Sendto(fd, []byte{0}, syscall.MSG_DONTWAIT,
				&syscall.SockaddrInet4{Port: runnerPort, Addr: clusterAddress(machine).As4()})
		}
		select {
		case <-tick.C:
		case <-stop:
			return
		}
	}
}

func closeAll(fds []int) {
	for _, fd := range fds {
		syscall.Close(fd)
	}
}

// jobNetwork is a peerNetwork with the sockets that the net stage gave.
type jobNetwork struct {
	net.Listener
	free chan int // sockets that aren't connected
	stop chan struct{}

	mu     sync.Mutex
	closed bool
	fds    []int
	open   map[*stockConn]bool
}

// newJobNetwork takes the sockets of runnerSocketsInside. `others` are the numbers of the cluster's other machines.
func newJobNetwork(fds []int, others []int) (*jobNetwork, error) {
	if len(fds) != 1+runnerSockets+1 {
		closeAll(fds)
		return nil, errors.New("the job's network has not the sockets that it should")
	}
	f := os.NewFile(uintptr(fds[0]), "runner's port")
	defer f.Close()
	l, err := net.FileListener(f)
	if err != nil {
		closeAll(fds[1:])
		return nil, err
	}
	n := &jobNetwork{Listener: l, free: make(chan int, runnerSockets), stop: make(chan struct{}),
		fds: fds[1 : 1+runnerSockets], open: map[*stockConn]bool{}}
	// Not under the lock of the others: a connection to a machine that is gone holds that for seconds.
	go giveSignsOfLife(fds[1+runnerSockets], others, n.stop)
	for _, fd := range n.fds {
		n.free <- fd
	}
	return n, nil
}

// stockConn is a connection whose socket is used again after it. No new one can be made: the network is another's.
type stockConn struct {
	net.Conn
	fd   int
	home *jobNetwork
	once sync.Once
}

func (n *jobNetwork) Dial(ctx context.Context, machine int) (net.Conn, error) {
	var fd int
	select {
	case fd = <-n.free:
	case <-ctx.Done():
		return nil, ctx.Err()
	}
	conn, err := n.connect(fd, machine)
	if err != nil {
		n.back(fd)
		return nil, err
	}
	c := &stockConn{Conn: conn, fd: fd, home: n}
	n.mu.Lock()
	closed := n.closed
	if !closed {
		n.open[c] = true
	}
	n.mu.Unlock()
	if closed {
		conn.Close()
		return nil, net.ErrClosed
	}
	return c, nil
}

const connectPatience = 10 // seconds

func (n *jobNetwork) connect(fd, machine int) (net.Conn, error) {
	n.mu.Lock()
	defer n.mu.Unlock() // against Close: this number could be another file's by then
	if n.closed {
		return nil, net.ErrClosed
	}
	if err := syscall.SetNonblock(fd, true); err != nil {
		return nil, err
	}
	err := syscall.Connect(fd, &syscall.SockaddrInet4{Port: runnerPort, Addr: clusterAddress(machine).As4()})
	if errors.Is(err, syscall.EINPROGRESS) {
		err = connected(fd)
	}
	if err != nil {
		return nil, fmt.Errorf("machine %d: %w", machine, err)
	}
	own, err := dupClosed(fd)
	if err != nil {
		return nil, err
	}
	f := os.NewFile(uintptr(own), "to a machine")
	defer f.Close()
	return net.FileConn(f)
}

func dupClosed(fd int) (int, error) {
	const dupCloexec = 1030 // F_DUPFD_CLOEXEC
	own, _, e := syscall.Syscall(syscall.SYS_FCNTL, uintptr(fd), dupCloexec, 0)
	if e != 0 {
		return -1, e
	}
	return int(own), nil
}

// connected waits for the end of a connect.
func connected(fd int) error {
	const pollOut = 4
	p := struct {
		fd              int32
		events, revents int16
	}{int32(fd), pollOut, 0}
	for end := time.Now().Add(connectPatience * time.Second); time.Now().Before(end); {
		wait := syscall.NsecToTimespec(int64(200 * time.Millisecond))
		n, _, e := syscall.Syscall6(syscall.SYS_PPOLL, uintptr(unsafe.Pointer(&p)), 1, uintptr(unsafe.Pointer(&wait)), 0, 0, 0)
		if e != 0 && e != syscall.EINTR {
			return e
		}
		if e == 0 && n > 0 {
			code, err := syscall.GetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_ERROR)
			if err == nil && code != 0 {
				err = syscall.Errno(code)
			}
			return err
		}
	}
	return syscall.ETIMEDOUT
}

func (c *stockConn) Close() error {
	err := net.ErrClosed
	c.once.Do(func() {
		err = c.Conn.Close()
		c.home.mu.Lock()
		delete(c.home.open, c)
		c.home.mu.Unlock()
		c.home.back(c.fd)
	})
	return err
}

// back takes a socket's connection from it, whatever state that is in, and leaves it ready for the next.
func (n *jobNetwork) back(fd int) {
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.closed {
		return
	}
	var nobody [16]byte // the address family AF_UNSPEC
	_, _, _ = syscall.Syscall(syscall.SYS_CONNECT, uintptr(fd), uintptr(unsafe.Pointer(&nobody[0])), uintptr(len(nobody)))
	_, _ = syscall.GetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_ERROR) // reading it clears it
	n.free <- fd
}

// Close ends every connection. The job's network lives for as long as something has one of its sockets.
func (n *jobNetwork) Close() error {
	err := n.Listener.Close()
	n.mu.Lock()
	defer n.mu.Unlock()
	if n.closed {
		return err
	}
	n.closed = true
	close(n.stop)
	for c := range n.open {
		c.Conn.Close()
	}
	closeAll(n.fds)
	return err
}
