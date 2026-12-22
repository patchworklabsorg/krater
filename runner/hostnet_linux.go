package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"net"
	"net/netip"
	"syscall"
)

// hostNetworks lists the IPv4 and IPv6 networks that this machine reaches in any way but its default route: every
// route of every routing table with its next hop, and every address of every interface.
func hostNetworks() ([]netip.Prefix, error) {
	var out []netip.Prefix
	data, err := syscall.NetlinkRIB(syscall.RTM_GETROUTE, syscall.AF_UNSPEC)
	if err != nil {
		return nil, fmt.Errorf("can't read the machine's routes: %w", err)
	}
	messages, err := syscall.ParseNetlinkMessage(data)
	if err != nil {
		return nil, err
	}
	for _, m := range messages {
		if m.Header.Type != syscall.RTM_NEWROUTE || len(m.Data) < syscall.SizeofRtMsg {
			continue
		}
		family, bits := m.Data[0], int(m.Data[1])
		if family != syscall.AF_INET && family != syscall.AF_INET6 {
			continue
		}
		attrs, err := syscall.ParseNetlinkRouteAttr(&m)
		if err != nil {
			return nil, err
		}
		found := bits == 0 // a default route: only its next hop counts
		for _, a := range attrs {
			hops, err := nextHops(a)
			if err != nil {
				return nil, err
			}
			out = append(out, hops...)
			if a.Attr.Type == syscall.RTA_DST && bits > 0 {
				addr, ok := netip.AddrFromSlice(a.Value)
				if !ok {
					return nil, errors.New("a route of this machine has no readable address")
				}
				out, found = append(out, netip.PrefixFrom(addr, bits).Masked()), true
			}
		}
		if !found {
			return nil, errors.New("a route of this machine has no address")
		}
	}
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil, fmt.Errorf("can't read the machine's addresses: %w", err)
	}
	for _, a := range addrs {
		if n, ok := a.(*net.IPNet); ok {
			addr, _ := netip.AddrFromSlice(n.IP)
			addr = addr.Unmap()
			bits, _ := n.Mask.Size()
			if addr.Is4() && bits > 32 {
				bits -= 96
			}
			out = append(out, netip.PrefixFrom(addr, bits).Masked(), netip.PrefixFrom(addr, addr.BitLen()))
		}
	}
	return out, nil
}

const (
	rtaVia       = 18 // a next hop of the other family
	rtaNextHopID = 30 // a next hop that is an object of its own, with nothing about it here
)

// nextHops are those in one attribute of a route. A route can have several, each with its weight.
func nextHops(a syscall.NetlinkRouteAttr) ([]netip.Prefix, error) {
	one := func(raw []byte) ([]netip.Prefix, error) {
		addr, ok := netip.AddrFromSlice(raw)
		if !ok {
			return nil, errors.New("a route of this machine has a next hop that can't be read")
		}
		return []netip.Prefix{netip.PrefixFrom(addr, addr.BitLen())}, nil
	}
	switch a.Attr.Type {
	case syscall.RTA_GATEWAY:
		return one(a.Value)
	case rtaVia:
		return one(a.Value[min(2, len(a.Value)):]) // the address's family comes first
	case rtaNextHopID:
		return nil, errors.New("a route of this machine uses a next hop object (`ip nexthop`), which the runner can't read")
	case syscall.RTA_MULTIPATH:
		var out []netip.Prefix
		for rest := a.Value; len(rest) > 0; {
			const header = syscall.SizeofRtNexthop
			size := 0
			if len(rest) >= header {
				size = int(binary.NativeEndian.Uint16(rest))
			}
			if size < header || size > len(rest) {
				return nil, errors.New("a route of this machine has next hops that can't be read")
			}
			for inner := rest[header:size]; len(inner) >= syscall.SizeofRtAttr; {
				n, kind := int(binary.NativeEndian.Uint16(inner)), binary.NativeEndian.Uint16(inner[2:])
				if n < syscall.SizeofRtAttr || n > len(inner) {
					return nil, errors.New("a route of this machine has next hops that can't be read")
				}
				hops, err := nextHops(syscall.NetlinkRouteAttr{Attr: syscall.RtAttr{Type: kind}, Value: inner[syscall.SizeofRtAttr:n]})
				if err != nil {
					return nil, err
				}
				out, inner = append(out, hops...), inner[min((n+3)&^3, len(inner)):]
			}
			rest = rest[min((size+3)&^3, len(rest)):]
		}
		return out, nil
	}
	return nil, nil
}

// hostListeners opens a port on every address of this machine, loopback too. The sandbox proves before each start that
// it reaches none of them: the rules are then not only set but in force.
type hostListeners struct {
	Addresses []string
	open      []net.Listener
}

func listenOnHost() (*hostListeners, error) {
	l := &hostListeners{}
	addrs, err := net.InterfaceAddrs()
	if err != nil {
		return nil, err
	}
	for _, a := range addrs {
		n, ok := a.(*net.IPNet)
		if !ok || n.IP.IsLinkLocalUnicast() {
			continue
		}
		ln, err := net.Listen("tcp", net.JoinHostPort(n.IP.String(), "0"))
		if err != nil {
			continue // an address that went away, or one the kernel doesn't let us use yet
		}
		l.open = append(l.open, ln)
		l.Addresses = append(l.Addresses, ln.Addr().String())
		go func() {
			for {
				c, err := ln.Accept()
				if err != nil {
					return
				}
				c.Close()
			}
		}()
	}
	if len(l.open) == 0 {
		return nil, errors.New("this machine has no address to test the job's network rules with")
	}
	return l, nil
}

func (l *hostListeners) Close() {
	for _, ln := range l.open {
		ln.Close()
	}
}
