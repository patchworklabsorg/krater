package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"net/netip"
	"os"
	"sync"
	"syscall"
)

// entry is one connection in the kernel's table of this namespace.
type entry struct {
	from, to string
	fromPort uint16
	id       string // the kernel's own number for it
	name     []byte // what the kernel needs to find it again
}

// table is that table, and a stand-in in tests.
type table interface {
	list(keep func(entry) bool) ([]entry, error)
	remove(entry) error // syscall.ENOENT: it is gone already
}

const forgetTries = 10

// forgetting has a lock for each name: two at once for one slot would be twice the work, and one slot never waits for another.
var forgetting sync.Map

// forget ends the connections that match, which are those of `whose`, and fails when one of them doesn't go. Entries come and go by themselves
// meanwhile: that is no error. The program `conntrack` isn't used, because it doesn't tell these cases apart.
func forget(t table, whose string, match func(entry) bool) error {
	lock, _ := forgetting.LoadOrStore(whose, &sync.Mutex{})
	lock.(*sync.Mutex).Lock()
	defer lock.(*sync.Mutex).Unlock()
	before := map[string]bool{}
	stays := 0
	for range forgetTries {
		found, err := t.list(match)
		if err != nil {
			return err
		}
		if len(found) == 0 {
			return nil
		}
		stays = 0
		for _, e := range found {
			if before[e.id] {
				stays++
			}
			before[e.id] = true
			if err := t.remove(e); err != nil && !errors.Is(err, syscall.ENOENT) {
				return fmt.Errorf("a connection can't be ended: %w", err)
			}
		}
	}
	if stays > 0 {
		return fmt.Errorf("%d connections don't end", stays)
	}
	return nil // each time only new ones: the slot is in use, and what it had before is gone
}

// ofSlot are a slot's connections in the relay's namespace, but for its hellos.
func ofSlot(address string) func(entry) bool {
	return func(e entry) bool { return e.from == address && e.to != jobSide }
}

// ofSlotOnHost are the same connections in the host's table, where only the ports tell the slot.
func (c *Config) ofSlotOnHost(slot int) func(entry) bool {
	each := c.portsEach()
	first := firstPort + slot*each
	return func(e entry) bool {
		return e.from == insideAddress && int(e.fromPort) >= first && int(e.fromPort) < first+each
	}
}

// kernelTable asks the kernel over netlink (linux/netfilter/nfnetlink_conntrack.h).
type kernelTable struct{}

const (
	messageGet, messageRemove = 1<<8 | 1, 1<<8 | 2
	entryNumber, entryZone    = 12, 18
	protoFrom                 = 2
	nested                    = 1 << 15
	dumpInterrupted           = 0x10
)

func request(kind uint16, flags int, attributes []byte) []byte {
	b := make([]byte, 16, 20+len(attributes))
	binary.NativeEndian.PutUint32(b, uint32(20+len(attributes)))
	binary.NativeEndian.PutUint16(b[4:], kind)
	binary.NativeEndian.PutUint16(b[6:], uint16(syscall.NLM_F_REQUEST|flags))
	return append(append(b, syscall.AF_INET, 0, 0, 0), attributes...)
}

func attribute(kind uint16, value []byte) []byte {
	b := make([]byte, 4, 8+len(value))
	binary.NativeEndian.PutUint16(b, uint16(4+len(value)))
	binary.NativeEndian.PutUint16(b[2:], kind)
	b = append(b, value...)
	return append(b, make([]byte, (4-len(b)%4)%4)...)
}

// ask sends one request and gives each answer to `each`, until the kernel says that there are no more.
func ask(message []byte, each func(syscall.NetlinkMessage)) error {
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_NETFILTER)
	if err != nil {
		return os.NewSyscallError("socket", err)
	}
	defer syscall.Close(fd)
	_ = syscall.SetsockoptTimeval(fd, syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 10})
	if err := syscall.Sendto(fd, message, 0, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK}); err != nil {
		return os.NewSyscallError("sendto", err)
	}
	buffer := make([]byte, 1<<16)
	for {
		n, _, err := syscall.Recvfrom(fd, buffer, 0)
		if errors.Is(err, syscall.EINTR) {
			continue
		}
		if err != nil {
			return os.NewSyscallError("recvfrom", err)
		}
		messages, err := syscall.ParseNetlinkMessage(buffer[:n])
		if err != nil {
			return err
		}
		for _, m := range messages {
			switch m.Header.Type {
			case syscall.NLMSG_DONE:
				return nil
			case syscall.NLMSG_ERROR:
				if len(m.Data) < 4 {
					return errors.New("the kernel's answer is too short")
				}
				if number := int32(binary.NativeEndian.Uint32(m.Data)); number != 0 {
					return syscall.Errno(-number)
				}
				return nil
			}
			each(m)
		}
	}
}

func (kernelTable) list(keep func(entry) bool) ([]entry, error) {
	for range forgetTries {
		var found []entry
		whole := true
		err := ask(request(messageGet, syscall.NLM_F_DUMP, nil), func(m syscall.NetlinkMessage) {
			whole = whole && m.Header.Flags&dumpInterrupted == 0
			if e, ok := parseEntry(m.Header.Type, m.Data); ok && keep(e) {
				found = append(found, e)
			}
		})
		if err != nil {
			return nil, err
		}
		if whole || len(found) > 0 { // part of a list is enough to go on with, but it doesn't say that there are none
			return found, nil
		}
	}
	return nil, errors.New("the kernel's list of connections changes too fast to read it")
}

func (kernelTable) remove(e entry) error {
	return ask(request(messageRemove, syscall.NLM_F_ACK, e.name), func(syscall.NetlinkMessage) {})
}

func parseEntry(kind uint16, data []byte) (entry, bool) {
	c, ok := parseConnection(kind, data)
	if !ok || c.ended {
		return entry{}, false
	}
	parts := attributes(data[netfilterHeaderLength:])
	proto := attributes(attributes(parts[jobsWay])[tupleProto])
	e := entry{from: c.from, to: c.to, fromPort: port(proto[protoFrom]), id: string(parts[entryNumber]), name: attribute(jobsWay|nested, parts[jobsWay])}
	for _, kind := range []uint16{entryNumber, entryZone} { // with its number, a new connection between the same ends stays
		if value, ok := parts[int(kind)]; ok {
			e.name = append(e.name, attribute(kind, value)...)
		}
	}
	a, err := netip.ParseAddr(e.from)
	return e, err == nil && a.Is4()
}
