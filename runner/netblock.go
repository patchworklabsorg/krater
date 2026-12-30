package main

import (
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"sort"
	"strings"
)

// The network rules of a job on a host (docs/compute/runner.md "The network of a sandboxed job"): the public
// internet over IPv4, and no private network. This file makes the rules; link_linux.go puts them in the job's network
// namespace. They are the same on every machine, because a job can find out what they refuse. What is the site's own
// among the public addresses is refused by the relay.

// specialNetworks are never public: private ranges, link-local with the clouds' metadata address, carrier NAT
// (Tailscale's addresses are there too), loopback, documentation, benchmark (the job's own address is there), multicast
// and reserved ranges.
var specialNetworks = mustPrefixes(
	"0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
	"192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
	"224.0.0.0/4", "240.0.0.0/4",
	// Azure's and Alibaba's metadata addresses; Alibaba's is in 100.64.0.0/10 already, Azure's is a public number.
	"168.63.129.16/32",
)

func mustPrefixes(list ...string) []netip.Prefix {
	out := make([]netip.Prefix, len(list))
	for i, s := range list {
		out[i] = netip.MustParsePrefix(s)
	}
	return out
}

// defaultResolvers answer a job's DNS questions. The machine's own resolver is on the site's network, and knows names
// that a job has no business with.
var defaultResolvers = []string{"1.1.1.1", "8.8.8.8"}

const maxSiteNetworks = 50 // as many as fit in one packet to the relay

type netPlan struct {
	Site      []netip.Prefix // public networks of the machine and its site, which the relay must refuse
	Resolvers []netip.Addr
	Cluster   bool // krater1 is there, to the other machines of a cluster job
}

// planNetwork finds the public ones among the networks that the host has a route or an address in (on any interface and
// in any routing table) and the site's own list. `site` are those that the host can't see by looking at its own routes.
func planNetwork(host []netip.Prefix, site, resolvers []string) (netPlan, error) {
	var public []netip.Prefix
	add := func(p netip.Prefix) {
		if !slices.ContainsFunc(specialNetworks, func(s netip.Prefix) bool { return s.Bits() <= p.Bits() && s.Contains(p.Addr()) }) {
			public = append(public, p)
		}
	}
	for _, p := range host {
		if p = p.Masked(); p.Addr().Is4() && p.Bits() > 1 { // /0 and the two /1 halves some VPNs set are "everything"
			add(p)
		}
	}
	for _, s := range site {
		p, err := netip.ParsePrefix(s)
		if err != nil {
			return netPlan{}, fmt.Errorf("site network %q isn't a prefix like 192.0.2.0/24", s)
		}
		if p.Addr().Is4() { // a job has no IPv6 at all
			if p.Bits() < 2 {
				return netPlan{}, fmt.Errorf("site network %q would block the whole internet", s)
			}
			add(p.Masked())
		}
	}
	plan := netPlan{Site: collapse(public)}
	if len(plan.Site) > maxSiteNetworks {
		return netPlan{}, fmt.Errorf("this site has more than %d public networks: name larger ones that hold them", maxSiteNetworks)
	}
	if len(resolvers) == 0 {
		resolvers = defaultResolvers
	}
	for _, s := range resolvers {
		addr, err := netip.ParseAddr(s)
		if err != nil || !addr.Is4() {
			return netPlan{}, fmt.Errorf("resolver %q isn't an IPv4 address", s)
		}
		if plan.blocks(addr) {
			return netPlan{}, errors.New("a resolver is in a network that jobs can't reach: name a public one")
		}
		plan.Resolvers = append(plan.Resolvers, addr)
	}
	return plan, nil
}

// collapse sorts the prefixes and leaves out those inside another.
func collapse(in []netip.Prefix) []netip.Prefix {
	sort.Slice(in, func(i, j int) bool {
		if in[i].Bits() != in[j].Bits() {
			return in[i].Bits() < in[j].Bits()
		}
		return in[i].Addr().Less(in[j].Addr())
	})
	var out []netip.Prefix
next:
	for _, p := range in {
		for _, q := range out {
			if q.Contains(p.Addr()) {
				continue next
			}
		}
		out = append(out, p)
	}
	return out
}

func (p netPlan) blocks(addr netip.Addr) bool {
	return slices.ContainsFunc(slices.Concat(specialNetworks, p.Site), func(b netip.Prefix) bool { return b.Contains(addr) })
}

const refuse = "reject with icmpx admin-prohibited"

// outRules are the output chain's rules in order. Everything that no rule accepts is dropped: IPv6, ICMP and all
// other protocols, and mail to port 25 so that nobody sends spam from the relay's address.
func (p netPlan) outRules() []string {
	var rules []string
	if p.Cluster {
		// The runners' own port, on this machine and the others: first, and also for what stays on this machine.
		rules = append(rules, fmt.Sprintf("tcp dport %d meta mark != 0x%08x drop", runnerPort, runnerMark))
	}
	rules = append(rules, `oifname "lo" accept`)
	if p.Cluster {
		// Before the refusals, whose ranges have these addresses. At the other end is a job's namespace like this one.
		rules = append(rules, `oifname "`+clusterLink+`" ip daddr `+clusterRange.String()+` accept`)
	}
	for _, b := range specialNetworks {
		rules = append(rules, "ip daddr "+nftPrefix(b)+" "+refuse)
	}
	for _, r := range p.Resolvers {
		rules = append(rules, "ip daddr "+r.String()+" udp dport 53 accept", "ip daddr "+r.String()+" tcp dport 53 accept")
	}
	for _, port := range []string{"25", "53"} {
		rules = append(rules, "udp dport "+port+" "+refuse, "tcp dport "+port+" "+refuse)
	}
	return append(rules, "meta nfproto ipv4 meta l4proto 6 accept", "meta nfproto ipv4 meta l4proto 17 accept", // TCP and UDP
		"meta nfproto ipv6 "+refuse)
}

func (p netPlan) inRules() []string {
	rules := []string{`iifname "lo" accept`, "ct state established,related accept"}
	if p.Cluster {
		rules = append(rules, `iifname "`+clusterLink+`" ip saddr `+clusterRange.String()+` accept`)
	}
	return rules
}

func nftPrefix(p netip.Prefix) string {
	if p.IsSingleIP() {
		return p.Addr().String()
	}
	return p.String()
}

// script is what `nft -f` loads.
func (p netPlan) script() string {
	var b strings.Builder
	b.WriteString("flush ruleset\ntable inet krater {\n")
	chain := func(name, hook string, rules []string) {
		fmt.Fprintf(&b, "\tchain %s {\n\t\ttype filter hook %s priority 0; policy drop;\n", name, hook)
		for _, r := range rules {
			b.WriteString("\t\t" + r + "\n")
		}
		b.WriteString("\t}\n")
	}
	chain("job_out", "output", p.outRules())
	chain("job_in", "input", p.inRules())
	chain("job_forward", "forward", nil)
	b.WriteString("}\n")
	return b.String()
}

var spaces = regexp.MustCompile(`\s+`)

// check compares what `nft list ruleset` gives with what was loaded: exactly these chains, policies and rules, in
// this order. Anything else means the block isn't proven, and the job doesn't start.
func (p netPlan) check(listed string) error {
	want := []string{"table inet krater {"}
	chain := func(name, hook string, rules []string) {
		want = append(want, "chain "+name+" {", "type filter hook "+hook+" priority filter; policy drop;")
		want = append(append(want, rules...), "}")
	}
	chain("job_out", "output", p.outRules())
	chain("job_in", "input", p.inRules())
	chain("job_forward", "forward", nil)
	want = append(want, "}")
	var got []string
	for _, line := range strings.Split(listed, "\n") {
		if line = strings.TrimSpace(spaces.ReplaceAllString(line, " ")); line != "" {
			got = append(got, line)
		}
	}
	for i := range max(len(want), len(got)) {
		g, w := "nothing", "nothing"
		if i < len(got) {
			g = got[i]
		}
		if i < len(want) {
			w = want[i]
		}
		if g != w {
			return fmt.Errorf("the job's network rules aren't what was set: rule %d is %q, not %q", i, g, w)
		}
	}
	return nil
}
