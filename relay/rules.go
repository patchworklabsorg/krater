package main

import (
	"fmt"
	"slices"
	"strings"
)

// Two rule sets, each complete by itself for what a job may reach: one in the relay's own network namespace, and one on
// the host. The second also keeps the relay away from the host's services, whatever happens in the first.

// Ports that jobs have no use for and that abuse goes to: mail (spam), telnet and Android's debugger (worms that look
// for devices), Windows networking and remote desktop, VNC, and databases without a password.
var tcpPortsBlocked = []string{"23", "25", "135-139", "445", "465", "587", "1433", "2323", "2525", "3306", "3389",
	"5432", "5555", "5900-5910", "6379", "9200", "11211", "27017"}

func (c *Config) fill(rules string) string {
	var addresses, counters, up, down, fresh, refused, ports []string
	each := c.portsEach()
	for i, p := range c.Peers {
		first := firstPort + i*each
		ports = append(ports, fmt.Sprintf("\t\tip saddr %s oifname \"%s\" meta l4proto { tcp, udp } masquerade to :%d-%d", p.Address, inside, first, first+each-1))
		addresses = append(addresses, p.Address)
		for _, kind := range peerCounters {
			counters = append(counters, fmt.Sprintf("\tcounter %s-%s { }", kind, p.Name))
		}
		rule := func(field, kind string) string {
			return fmt.Sprintf("\t\tip %s %s counter name \"%s-%s\"", field, p.Address, kind, p.Name)
		}
		up, down = append(up, rule("saddr", "up")), append(down, rule("daddr", "down"))
		fresh, refused = append(fresh, rule("saddr", "new")), append(refused, rule("saddr", "refused"))
	}
	leave := fmt.Sprintf(":%d-%d", firstPort, firstPort+allPorts-1)
	if c.Outgoing != "" {
		leave = "snat ip to " + c.Outgoing + leave
	} else {
		leave = "masquerade to " + leave
	}
	lines := func(l []string) string { return strings.Join(l, "\n") }
	burst := func(mbytes int) string { return fmt.Sprint(max(mbytes/4, 1)) }
	private := "" // an empty list of elements is a syntax error
	if len(c.Blocked) > 0 {
		private = "elements = { " + strings.Join(c.Blocked, ", ") + " };"
	}
	return strings.NewReplacer(
		"$LINK", link, "$INSIDE", inside, "$HOSTUP", hostUp, "$RELAY", insideAddress, "$HOSTSIDE", hostAddress, "$UPLINK", c.Uplink,
		"$LEAVE", leave, "$PORTS", lines(ports), "$SLOTMASK", fmt.Sprintf("0x%x", 0xffff&^(each-1)), "$JOBSIDE", jobSide, "$HELLO", fmt.Sprint(helloPort), "$SIGN", fmt.Sprint(signPort), "$LISTEN", fmt.Sprint(c.ListenPort),
		"$JOBS", strings.Join(addresses, ", "), "$BLOCKED", strings.Join(slices.Concat(alwaysBlocked, c.HostAddresses), ", "),
		"$PRIVATE", private, "$TCP", strings.Join(tcpPortsBlocked, ", "),
		"$COUNTERS", lines(counters), "$COUNTUP", lines(up), "$COUNTDOWN", lines(down), "$COUNTNEW", lines(fresh),
		"$COUNTREFUSED", lines(refused), "$IDLE", fmt.Sprint(idleSeconds),
		"$RATE", fmt.Sprint(c.Limits.MBytesPerSecond), "$BURST", burst(c.Limits.MBytesPerSecond),
		"$PACKETS", fmt.Sprint(c.Limits.PacketsPerSecond), "$PBURST", fmt.Sprint(max(c.Limits.PacketsPerSecond/4, 1)),
		"$FRESH", fmt.Sprint(c.Limits.NewConnectionsPerSecond), "$FRBURST", fmt.Sprint(2*c.Limits.NewConnectionsPerSecond),
		"$OPEN", fmt.Sprint(c.Limits.Connections),
		"$ONELINK", fmt.Sprint(c.linkPackets()), "$ONEBURST", fmt.Sprint(max(c.linkPackets()/4, 1)),
		"$MACHINE", fmt.Sprint(c.linkPackets()*c.PerMachine), "$MBURST", fmt.Sprint(max(c.linkPackets()*c.PerMachine/4, 1)),
		"$ALLRATE", fmt.Sprint(c.Total.MBytesPerSecond), "$ALLBURST", burst(c.Total.MBytesPerSecond),
		"$ALLPACKETS", fmt.Sprint(c.Total.PacketsPerSecond), "$ALLPBURST", fmt.Sprint(max(c.Total.PacketsPerSecond/4, 1)),
		"$ALLFRESH", fmt.Sprint(c.Total.NewConnectionsPerSecond),
		// The kernel keeps a few hundred events for a reader that is late, and the relay ends when it loses one: a burst
		// must fit in there.
		"$ALLFRBURST", fmt.Sprint(c.Total.NewConnectionsPerSecond), "$ALLOPEN", fmt.Sprint(c.Total.Connections),
	).Replace(rules)
}

var peerCounters = []string{"up", "down", "new", "refused"}

// The order of the limits matters: a slot's own come first, so that what one slot sends too much never counts against
// all. What is counted for the month is what passed.
//
// The networks in the configuration's `blocked` aren't here but on the host. A job must not find out which they are, so
// everything here (answers, limits, counts, the table of connections) treats them as an address where nobody is.
const insideRules = `table inet krater_relay
delete table inet krater_relay
table inet krater_relay {
	counter throttled { }
	counter other { }
$COUNTERS
	ct timeout idle {
		protocol tcp
		l3proto ip
		policy = { established: $IDLE, close_wait: 30 }
	}
	set blocked { type ipv4_addr; flags interval; auto-merge; elements = { $BLOCKED }; }
	set jobs { type ipv4_addr; elements = { $JOBS }; }
	set cut { type ipv4_addr; }
	set up { type ipv4_addr; size 65535; flags dynamic; }
	set down { type ipv4_addr; size 65535; flags dynamic; }
	set packets_up { type ipv4_addr; size 65535; flags dynamic; }
	set packets_down { type ipv4_addr; size 65535; flags dynamic; }
	set fresh { type ipv4_addr; size 65535; flags dynamic; }
	set open { type ipv4_addr; size 65535; flags dynamic; }
	set ssh { type ipv4_addr; size 65535; flags dynamic; }
	set names { type ipv4_addr; size 65535; flags dynamic; }
	set hello { type ipv4_addr; size 65535; flags dynamic; }

	chain forward {
		type filter hook forward priority filter - 10; policy drop;
		iifname "$LINK" oifname "$INSIDE" jump from_job
		iifname "$INSIDE" oifname "$LINK" jump to_job
	}
	chain from_job {
		ip saddr != @jobs counter name "other" drop
		ip saddr @cut drop
		update @packets_up { ip saddr limit rate over $PACKETS/second burst $PBURST packets } counter name "throttled" drop
		update @up { ip saddr limit rate over $RATE mbytes/second burst $BURST mbytes } counter name "throttled" drop
		ip daddr @blocked goto refuse
		meta l4proto != { tcp, udp } goto refuse
		udp dport != 53 goto refuse
		tcp dport { $TCP } goto refuse
		udp dport 53 update @names { ip saddr limit rate over 20/second burst 100 packets } counter name "throttled" drop
		limit rate over $ALLPACKETS/second burst $ALLPBURST packets counter name "throttled" drop
		limit rate over $ALLRATE mbytes/second burst $ALLBURST mbytes counter name "throttled" drop
		ct state established,related goto count_up
		ct state != new drop
		update @fresh { ip saddr limit rate over $FRESH/second burst $FRBURST packets } counter name "throttled" drop
		tcp dport 22 update @ssh { ip saddr limit rate over 10/minute burst 10 packets } counter name "throttled" drop
		limit rate over $ALLFRESH/second burst $ALLFRBURST packets counter name "throttled" drop
		add @open { ip saddr ct count over $OPEN } counter name "throttled" drop
		ct count over $ALLOPEN counter name "throttled" drop
		ip protocol tcp ct timeout set "idle"
$COUNTNEW
		goto count_up
	}
	chain count_up {
$COUNTUP
		accept
	}
	chain count_refused {
$COUNTREFUSED
	}
	chain refuse {
		jump count_refused
		reject with icmpx admin-prohibited
	}
	chain to_job {
		ip daddr @cut drop
		ct state != { established, related } counter name "other" drop
		update @packets_down { ip daddr limit rate over $PACKETS/second burst $PBURST packets } counter name "throttled" drop
		update @down { ip daddr limit rate over $RATE mbytes/second burst $BURST mbytes } counter name "throttled" drop
		limit rate over $ALLPACKETS/second burst $ALLPBURST packets counter name "throttled" drop
		limit rate over $ALLRATE mbytes/second burst $ALLBURST mbytes counter name "throttled" drop
$COUNTDOWN
		accept
	}
	chain input {
		type filter hook input priority filter - 10; policy drop;
		iifname "lo" accept
		iifname "$LINK" ip saddr @jobs ip saddr != @cut ip daddr $JOBSIDE udp dport $HELLO update @hello { ip saddr limit rate 2/second burst 4 packets } accept
	}
	chain leave {
		type nat hook postrouting priority srcnat; policy accept;
$PORTS
	}
}
`

// The host's other tables stay as they are, and a packet must pass them too. Every rule here is about the relay's link
// or the relay's port. The limits for all jobs are here a second time: the relay's own program could change those in its
// namespace, if someone took it over, and can't change these. Here a slot is known by its ports, and comes first too.
const hostRules = `table inet krater_relay
delete table inet krater_relay
table inet krater_relay {
	counter refused { }
	counter throttled { }
	ct timeout idle {
		protocol tcp
		l3proto ip
		policy = { established: $IDLE, close_wait: 30 }
	}
	set blocked { type ipv4_addr; flags interval; auto-merge; elements = { $BLOCKED }; }
	set private { type ipv4_addr; flags interval; auto-merge; $PRIVATE }
	set slots_up { type inet_service; size 1024; flags dynamic; }
	set slots_down { type inet_service; size 1024; flags dynamic; }
	set slots_packets_up { type inet_service; size 1024; flags dynamic; }
	set slots_packets_down { type inet_service; size 1024; flags dynamic; }
	set slots_fresh { type inet_service; size 1024; flags dynamic; }
	set slots_open { type inet_service; size 1024; flags dynamic; }
	set links { type ipv4_addr . inet_service; size 65535; flags dynamic,timeout; timeout 10s; }
	set machines { type ipv4_addr; size 65535; flags dynamic,timeout; timeout 10m; }

	chain machines_in {
		type filter hook prerouting priority raw; policy accept;
		udp dport $LISTEN fib daddr type local jump from_machine
	}
	chain from_machine {
		meta nfproto != ipv4 counter name "refused" drop
		update @links { ip saddr . udp sport limit rate over $ONELINK/second burst $ONEBURST packets } counter name "throttled" drop
		update @machines { ip saddr limit rate over $MACHINE/second burst $MBURST packets } counter name "throttled" drop
	}
	chain forward {
		type filter hook forward priority filter - 10; policy accept;
		iifname "$HOSTUP" jump from_relay
		oifname "$HOSTUP" jump to_relay
	}
	chain from_relay {
		ip saddr != $RELAY counter name "refused" drop
		meta nfproto != ipv4 counter name "refused" drop
		oifname != "$UPLINK" counter name "refused" drop
		ip daddr @blocked counter name "refused" drop
		ip daddr @private counter name "refused" drop
		meta l4proto != { tcp, udp } counter name "refused" drop
		update @slots_packets_up { th sport & $SLOTMASK limit rate over $PACKETS/second burst $PBURST packets } counter name "throttled" drop
		update @slots_up { th sport & $SLOTMASK limit rate over $RATE mbytes/second burst $BURST mbytes } counter name "throttled" drop
		limit rate over $ALLPACKETS/second burst $ALLPBURST packets counter name "throttled" drop
		limit rate over $ALLRATE mbytes/second burst $ALLBURST mbytes counter name "throttled" drop
		ct state new update @slots_fresh { th sport & $SLOTMASK limit rate over $FRESH/second burst $FRBURST packets } counter name "throttled" drop
		ct state new add @slots_open { th sport & $SLOTMASK ct count over $OPEN } counter name "throttled" drop
		ct state new limit rate over $ALLFRESH/second burst $ALLFRBURST packets counter name "throttled" drop
		ct state new ct count over $ALLOPEN counter name "throttled" drop
		ct state new ip protocol tcp ct timeout set "idle"
	}
	chain to_relay {
		ct state != { established, related } counter name "refused" drop
		meta l4proto { tcp, udp } update @slots_packets_down { th dport & $SLOTMASK limit rate over $PACKETS/second burst $PBURST packets } counter name "throttled" drop
		meta l4proto { tcp, udp } update @slots_down { th dport & $SLOTMASK limit rate over $RATE mbytes/second burst $BURST mbytes } counter name "throttled" drop
		meta l4proto != { tcp, udp } limit rate over 100/second counter name "throttled" drop
		limit rate over $ALLPACKETS/second burst $ALLPBURST packets counter name "throttled" drop
		limit rate over $ALLRATE mbytes/second burst $ALLBURST mbytes counter name "throttled" drop
	}
	chain input {
		type filter hook input priority filter - 10; policy accept;
		iifname "$HOSTUP" counter name "refused" drop
	}
	chain output {
		type filter hook output priority filter - 10; policy accept;
		ip daddr $HOSTSIDE udp dport $SIGN drop
	}
	chain leave {
		type nat hook postrouting priority srcnat - 1; policy accept;
		ip saddr $RELAY oifname "$UPLINK" meta l4proto { tcp, udp } $LEAVE
	}
}
`
