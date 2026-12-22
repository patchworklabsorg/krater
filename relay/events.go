package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"net/netip"
	"os"
	"syscall"
)

// connection is what the kernel tells about one: addresses and ports, and nothing of what is in it.
type connection struct {
	ended    bool
	protocol string
	from, to string
	toPort   uint16
	port     uint16 // that the world sees: the job's own is changed on the way
}

// The kernel's groups of listeners for connections (linux/netfilter/nfnetlink_compat.h).
const (
	newConnections   = 1
	endedConnections = 4
)

// listen subscribes to the kernel's events about connections in this namespace. `conntrack -E` does the same, but its
// buffer holds 160 of them, and the kernel drops what it has no room for.
func listen(group uint32) (int, error) {
	fd, err := syscall.Socket(syscall.AF_NETLINK, syscall.SOCK_RAW|syscall.SOCK_CLOEXEC, syscall.NETLINK_NETFILTER)
	if err != nil {
		return -1, err
	}
	_ = syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_RCVBUF, 8<<20) // the kernel gives what net.core.rmem_max allows
	if err := syscall.Bind(fd, &syscall.SockaddrNetlink{Family: syscall.AF_NETLINK, Groups: group}); err != nil {
		return -1, os.NewSyscallError("bind", err)
	}
	return fd, nil
}

// errLost: the kernel dropped events, because they came faster than we read them.
var errLost = errors.New("the kernel lost some events about connections")

func readEvents(fd int, buffer []byte) ([]connection, error) {
	n, _, err := syscall.Recvfrom(fd, buffer, 0)
	switch {
	case errors.Is(err, syscall.EINTR):
		return nil, nil
	case errors.Is(err, syscall.ENOBUFS):
		return nil, errLost
	case err != nil:
		return nil, err
	}
	messages, err := syscall.ParseNetlinkMessage(buffer[:n])
	if err != nil {
		return nil, err
	}
	var found []connection
	for _, m := range messages {
		if c, ok := parseConnection(m.Header.Type, m.Data); ok {
			found = append(found, c)
		}
	}
	return found, nil
}

// The attributes in an event (linux/netfilter/nfnetlink_conntrack.h).
const (
	eventNew, eventEnded  = 1 << 8, 1<<8 | 2
	jobsWay, answersWay   = 1, 2 // the job's own direction, and that of the answers
	tupleIP, tupleProto   = 1, 2
	ipv4From, ipv4To      = 1, 2
	protoNumber           = 1
	protoTo               = 3
	netfilterHeaderLength = 4
)

func parseConnection(kind uint16, data []byte) (connection, bool) {
	if (kind != eventNew && kind != eventEnded) || len(data) < netfilterHeaderLength {
		return connection{}, false
	}
	c := connection{ended: kind == eventEnded}
	for way, tuple := range attributes(data[netfilterHeaderLength:]) {
		if way != jobsWay && way != answersWay {
			continue
		}
		parts := attributes(tuple)
		ip, proto := attributes(parts[tupleIP]), attributes(parts[tupleProto])
		if way == answersWay {
			c.port = port(proto[protoTo])
			continue
		}
		a, ok := netip.AddrFromSlice(ip[ipv4From])
		b, ok2 := netip.AddrFromSlice(ip[ipv4To])
		if !ok || !ok2 || len(proto[protoNumber]) != 1 {
			return connection{}, false
		}
		c.from, c.to, c.toPort = a.String(), b.String(), port(proto[protoTo])
		switch number := proto[protoNumber][0]; number {
		case syscall.IPPROTO_TCP:
			c.protocol = "tcp"
		case syscall.IPPROTO_UDP:
			c.protocol = "udp"
		default:
			c.protocol = fmt.Sprint("protocol ", number)
		}
	}
	return c, c.from != ""
}

func port(b []byte) uint16 {
	if len(b) != 2 {
		return 0
	}
	return binary.BigEndian.Uint16(b)
}

// attributes splits a list of netlink attributes: length (with these four bytes), kind, value, up to a multiple of four.
func attributes(b []byte) map[int][]byte {
	out := map[int][]byte{}
	for len(b) >= 4 {
		length, kind := int(binary.NativeEndian.Uint16(b)), int(binary.NativeEndian.Uint16(b[2:])&0x3fff)
		if length < 4 || length > len(b) {
			break
		}
		out[kind] = b[4:length]
		b = b[min((length+3)&^3, len(b)):]
	}
	return out
}
