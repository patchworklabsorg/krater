package main

import (
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"
)

const capNetAdmin = 12

// run starts `inner` in a user namespace and a network namespace of its own. So its right to change a network holds for
// the relay's namespace only: with a right that systemd gives, it could put links of its own into the host's.
func (c *Config) run() error {
	runtime.LockOSThread() // Pdeathsig is about this thread
	cmd := exec.Command("/proc/self/exe", append(os.Args[1:len(os.Args)-1:len(os.Args)-1], "inner")...)
	cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Cloneflags:  syscall.CLONE_NEWUSER | syscall.CLONE_NEWNET,
		UidMappings: []syscall.SysProcIDMap{{ContainerID: os.Getuid(), HostID: os.Getuid(), Size: 1}},
		GidMappings: []syscall.SysProcIDMap{{ContainerID: os.Getgid(), HostID: os.Getgid(), Size: 1}},
		AmbientCaps: []uintptr{capNetAdmin},
		Pdeathsig:   syscall.SIGKILL,
	}
	if err := cmd.Start(); err != nil {
		return err
	}
	ended := make(chan error, 1)
	go func() { ended <- cmd.Wait() }()
	started, joined, wait := time.Now(), false, 100*time.Millisecond // `up` loads the host's rules soon after the start
	for {
		select {
		case err := <-ended:
			return innerEnded(err)
		case <-time.After(wait):
		}
		if err := hostHolds(); err == nil {
			joined, wait = true, *every
		} else if joined || time.Since(started) > time.Minute {
			_ = cmd.Process.Kill()
			<-ended
			return err
		}
	}
}

func innerEnded(err error) error {
	if exit := (*exec.ExitError)(nil); errors.As(err, &exit) && exit.ExitCode() == exitStopped {
		return errStopped
	}
	return err
}

func (c *Config) inner() error {
	links, err := net.Interfaces()
	if err != nil {
		return err
	}
	if len(links) != 1 || links[0].Flags&net.FlagLoopback == 0 {
		return errors.New("`inner` is for `run` only: it needs a network namespace of its own, with nothing in it")
	}
	s, err := readState()
	if err != nil {
		return err
	}
	if s.Stopped != "" {
		return fmt.Errorf("%w: %s. `krater-relay resume` lets it start again", errStopped, s.Stopped)
	}
	if err := errors.Join(loadRules(c.fill(insideRules)), run("", "ip", "link", "set", "lo", "up")); err != nil {
		return err
	}
	w := &watcher{c: c, s: s, last: map[string]int64{}, reached: map[string]*destinations{}, cutPeer: cutPeer, alert: alert}
	w.newMinute(time.Now())
	slots := map[string]Peer{}
	for _, p := range c.Peers {
		slots[p.Address] = p
		if why := s.Cut[p.Name]; why != "" {
			fmt.Fprintf(os.Stderr, "%s stays cut off: %s\n", p.Name, why)
			if err := cutPeer(p); err != nil {
				return err
			}
		}
	}

	seen, failed := make(chan connection, 1000), make(chan error, 3)
	// Without a log of connections nobody could answer a complaint, so the relay ends when this does, or when it loses
	// one. The ends of connections are apart, because one command can end a thousand of them, and are less important.
	incomplete := func() error { return errors.New("the log isn't complete: the kernel lost new connections") }
	if err := events(newConnections, seen, incomplete, failed); err != nil {
		return err
	}
	some := func() error { fmt.Fprintln(os.Stderr, "the log lost some ends of connections"); return nil }
	if err := events(endedConnections, seen, some, failed); err != nil {
		return err
	}
	if err := tracked(seen, failed); err != nil {
		return err
	}
	hellos, err := net.ListenPacket("udp4", fmt.Sprint(":", helloPort))
	if err != nil {
		return err
	}
	go func() { failed <- answerHellos(hellos, slots, c.blocks, endAll) }()
	if err := ready(); err != nil {
		return err
	}

	var log connectionLog
	quiet := silence{}
	ticker := time.NewTicker(*every)
	defer ticker.Stop()
	for {
		select {
		case err := <-failed:
			return err
		case found := <-seen:
			slot, ok := slots[found.from]
			if !ok || found.to == jobSide { // a hello
				continue
			}
			if err := log.write(time.Now(), slot.Name, found); err != nil {
				return err
			}
			if !found.ended {
				if err := w.connected(slot, found.to); err != nil {
					return err
				}
			}
		case now := <-ticker.C:
			if err := w.tick(now); err != nil {
				return err
			}
			if _, err := net.InterfaceByName(link); err != nil {
				continue // `up` hasn't made it yet
			}
			received, err := output("", "wg", "show", link, "transfer")
			if err != nil {
				return err
			}
			for _, p := range c.Peers {
				if s.Cut[p.Name] != "" && strings.Contains(received, p.PublicKey) { // `up` made it again
					if err := cutPeer(p); err != nil {
						return err
					}
				}
			}
			for _, p := range quiet.ended(now, received, c.Peers) {
				if _, err := endAll(p); err != nil { // someone uses it again at this moment, or the next look tries again
					fmt.Fprintf(os.Stderr, "%s: %v\n", p.Name, err)
					quiet.again(p)
				}
			}
		}
	}
}

func (w *watcher) tick(now time.Time) error {
	listed, err := output("", "nft", "-j", "list", "counters", "table", "inet", "krater_relay")
	if err != nil {
		return err
	}
	counters, err := parseCounters(listed)
	if err != nil {
		return err
	}
	logs, err := tidyLogs(now, w.c.LogDays)
	if err != nil {
		return err
	}
	var disk syscall.Statfs_t
	if err := syscall.Statfs(*logDir, &disk); err != nil {
		return err
	}
	counted := w.count(now, counters, logs, int64(disk.Bavail)*int64(disk.Bsize))
	return errors.Join(counted, writeMetrics(w.metrics(now, counters, logs)))
}

func writeMetrics(text string) error {
	return replaceFile(filepath.Join(*runDir, "metrics.prom"), []byte(text), 0o644)
}

// alert writes to the journal, and all that is wrong now to a file that a push message can be made from.
func alert(text, all string) {
	fmt.Fprintln(os.Stderr, "ALERT", text)
	if err := replaceFile(filepath.Join(*runDir, "alert"), []byte(all), 0o644); err != nil {
		fmt.Fprintln(os.Stderr, "the alert has no file:", err)
	}
}

// cutPeer also takes the slot's key away, so that the host spends no more on what the slot sends.
func cutPeer(p Peer) error {
	if err := run("", "nft", "add", "element", "inet", "krater_relay", "cut", "{ "+p.Address+" }"); err != nil {
		return err
	}
	if run("", "ip", "link", "show", link) == nil {
		if err := run("", "wg", "set", link, "peer", p.PublicKey, "remove"); err != nil {
			return err
		}
	}
	_, err := endAll(p)
	return err
}

// endAll ends all connections of a slot, here and in the host's table. The second can fail alone: then nothing is open
// that a job could use, but what is left there counts against the slot, so a new job must not start.
func endAll(p Peer) (onHost, err error) {
	if err := forget(kernelTable{}, p.Name, ofSlot(p.Address)); err != nil {
		return nil, err
	}
	if onHost = askHost(p.Name); onHost != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", p.Name, onHost)
	}
	return onHost, nil
}

// silence finds the slots whose machine sent nothing for longer than a living link can be silent (its keepalive is 25
// seconds). Their job has ended, so its connections do too.
type silence map[string]*quietPeer

type quietPeer struct {
	received string
	since    time.Time
	told     bool
}

const quietAfter = 2 * time.Minute

// again: the next look finds the slot once more, if it is still silent.
func (s silence) again(p Peer) { s[p.Name].told = false }

func (s silence) ended(now time.Time, transfer string, peers []Peer) (ended []Peer) {
	received := map[string]string{}
	for _, line := range strings.Split(transfer, "\n") {
		if f := strings.Fields(line); len(f) == 3 {
			received[f[0]] = f[1]
		}
	}
	for _, p := range peers {
		q := s[p.Name]
		if q == nil || q.received != received[p.PublicKey] {
			s[p.Name] = &quietPeer{received: received[p.PublicKey], since: now}
		} else if !q.told && now.Sub(q.since) >= quietAfter {
			q.told = true
			ended = append(ended, p)
		}
	}
	return ended
}

// answerHellos: a job's machine says hello before the job's first process starts, and waits for the answer. What the
// slot's last job left open ends before that, or there is no answer and no job. It can't be used against another slot: a
// slot has one address, and an error is not the end of the relay, because a slot can cause one. A connection that goes on
// while it is ended comes back at once, and looks to the kernel like the one that was there.
//
// Each slot has its hellos answered apart from the others', one at a time: a slot that says hello all the time, with
// connections that never rest, is work without end on a slow machine, and that is its own loss too.
//
// The hello has the site's public networks, one in a line. If one isn't in `blocked`, the answer says so, and the machine
// starts no job. A job can't ask: its own rules keep it from this address.
func answerHellos(socket net.PacketConn, slots map[string]Peer, blocks func(string) bool, end func(Peer) (onHost, err error)) error {
	waiting := map[string]chan hello{}
	for address, slot := range slots {
		w := make(chan hello, 1)
		waiting[address] = w
		go func() {
			for h := range w {
				h.answer(socket, slot, blocks, end)
			}
		}()
	}
	defer func() {
		for _, w := range waiting {
			close(w)
		}
	}()
	buffer := make([]byte, mtu)
	for {
		n, from, err := socket.ReadFrom(buffer)
		if err != nil {
			return err
		}
		w, ok := waiting[from.(*net.UDPAddr).IP.String()]
		said, networks, _ := strings.Cut(string(buffer[:n]), "\n")
		if !ok || said != helloText {
			continue
		}
		select { // the newest counts: who sent the one before it asks again, or is gone
		case <-w:
		default:
		}
		w <- hello{from, strings.Fields(networks)}
	}
}

type hello struct {
	from     net.Addr
	networks []string
}

func (h hello) answer(socket net.PacketConn, slot Peer, blocks func(string) bool, end func(Peer) (onHost, err error)) {
	if slices.ContainsFunc(h.networks, func(s string) bool { return !blocks(s) }) {
		fmt.Fprintf(os.Stderr, "%s: a network of its site isn't in blocked, so it runs no jobs\n", slot.Name)
		_, _ = socket.WriteTo([]byte(openText), h.from)
		return
	}
	onHost, err := end(slot)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: a hello stays without an answer: %v\n", slot.Name, err)
	}
	if err == nil && onHost == nil {
		_, _ = socket.WriteTo([]byte(readyText), h.from) // without an answer the machine asks again
	}
}

const helloText, readyText, openText = "krater-relay hello 1", "krater-relay ready 1", "krater-relay open 1"

// hostHolds asks the host's table of rules for a sign of life: it is what drops this packet, and then the kernel says so
// at once. Someone who loads a firewall again can take the table away.
func hostHolds() error {
	c, err := net.Dial("udp4", fmt.Sprint(hostAddress, ":", signPort))
	if err != nil {
		return err
	}
	defer c.Close()
	if _, err = c.Write([]byte("?")); errors.Is(err, syscall.EPERM) {
		return nil
	}
	return errors.New("the host's rules for the relay aren't there")
}

// events sends all that the kernel tells to seen. An error of lost is the end of it.
func events(group uint32, seen chan<- connection, lost func() error, failed chan<- error) error {
	fd, err := listen(group)
	if err != nil {
		return fmt.Errorf("the kernel doesn't tell about connections: is nf_conntrack_netlink there? %w", err)
	}
	go func() {
		buffer := make([]byte, 1<<16)
		for {
			found, err := readEvents(fd, buffer)
			if errors.Is(err, errLost) {
				err = lost()
			}
			if err != nil {
				failed <- err
				return
			}
			for _, c := range found {
				seen <- c
			}
		}
	}()
	return nil
}

// tracked waits until a connection of our own, and its end, came back as events: from then on none is missed.
func tracked(seen <-chan connection, failed <-chan error) error {
	const self = "127.0.0.1"
	ending := false
	for try := 0; try < 50; try++ {
		if !ending {
			c, err := net.Dial("udp4", self+":9")
			if err != nil {
				return err
			}
			_, _ = c.Write([]byte("?"))
			c.Close()
		} else if err := forget(kernelTable{}, self, func(e entry) bool { return e.from == self }); err != nil {
			return err
		}
		wait := time.After(100 * time.Millisecond)
		for again := true; again; {
			select {
			case err := <-failed:
				return err
			case c := <-seen:
				if c.from == self && c.ended == ending {
					if ending {
						return nil
					}
					ending, again = true, false
				}
			case <-wait:
				again = false
				ending = false
			}
		}
	}
	return errors.New("the kernel doesn't tell about connections")
}

// ready tells systemd that the rules are loaded: only then `up` makes links.
func ready() error {
	path := os.Getenv("NOTIFY_SOCKET")
	if path == "" {
		return nil
	}
	if strings.HasPrefix(path, "@") {
		path = "\x00" + path[1:]
	}
	c, err := net.DialUnix("unixgram", nil, &net.UnixAddr{Name: path, Net: "unixgram"})
	if err != nil {
		return err
	}
	defer c.Close()
	_, err = c.Write([]byte("READY=1"))
	return err
}
