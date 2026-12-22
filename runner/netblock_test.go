package main

import (
	"fmt"
	"net/netip"
	"strings"
	"testing"
)

func testPlan(t *testing.T, host []string, site, dns []string) netPlan {
	t.Helper()
	plan, err := planNetwork(mustPrefixes(host...), site, dns)
	if err != nil {
		t.Fatal(err)
	}
	return plan
}

func TestTheRulesAreTheSameOnEveryMachine(t *testing.T) {
	here := testPlan(t, []string{"192.168.1.7/24", "44.10.2.9/23"}, []string{"55.1.0.0/16", "10.9.0.0/16"}, nil)
	if got, want := here.script(), testPlan(t, nil, nil, nil).script(); got != want {
		t.Errorf("a job can find out what the machine's networks are:\n%s", got)
	}
	if got := fmt.Sprint(here.Site); got != "[55.1.0.0/16 44.10.2.0/23]" {
		t.Errorf("the relay is asked about %s", got)
	}
	many := make([]string, 60)
	for i := range many {
		many[i] = fmt.Sprintf("55.%d.0.0/16", i)
	}
	if _, err := planNetwork(nil, many, nil); err == nil {
		t.Error("more networks than fit in a hello were accepted")
	}
}

func TestThePlanBlocksEveryNetworkOfTheHostAndTheSite(t *testing.T) {
	// Two links on separate subnets, one with a public range, a VPN that takes the default route in halves, and a
	// network behind the site's router that only the site's list knows.
	plan := testPlan(t, []string{"192.168.1.7/24", "44.10.2.9/23", "0.0.0.0/0", "0.0.0.0/1", "128.0.0.0/1", "44.99.0.0/16",
		"2600::1/64"}, []string{"55.1.0.0/16", "2600:1::/32"}, nil)

	for _, addr := range []string{"10.1.2.3", "172.31.0.1", "192.168.77.1", "169.254.169.254", "100.100.100.200",
		"168.63.129.16", "127.0.0.1", "224.0.0.1", "255.255.255.255", "44.10.3.200", "44.99.1.1", "55.1.200.1", "0.0.0.0"} {
		if !plan.blocks(netip.MustParseAddr(addr)) {
			t.Errorf("%s isn't blocked", addr)
		}
	}
	for _, addr := range []string{"1.1.1.1", "18.0.0.1", "44.10.4.1", "172.32.0.1", "192.169.0.1", "223.255.255.255"} {
		if plan.blocks(netip.MustParseAddr(addr)) {
			t.Errorf("%s is blocked, and it's public", addr)
		}
	}
}

func TestAPlanRefusesWhatItCantCarryOut(t *testing.T) {
	for name, c := range map[string]struct{ site, dns []string }{
		"a private resolver":         {nil, []string{"192.168.1.1"}},
		"a resolver at the site":     {[]string{"55.1.0.0/16"}, []string{"55.1.0.1"}},
		"a name as resolver":         {nil, []string{"dns.example"}},
		"a site network that isn't":  {[]string{"not a network"}, nil},
		"a block of the whole world": {[]string{"0.0.0.0/0"}, nil},
	} {
		if _, err := planNetwork(nil, c.site, c.dns); err == nil {
			t.Errorf("%s was accepted", name)
		}
	}
}

func TestTheRulesAreCheckedLineByLine(t *testing.T) {
	plan := testPlan(t, nil, nil, nil)
	listed := strings.ReplaceAll(strings.TrimPrefix(plan.script(), "flush ruleset\n"), "priority 0", "priority filter")
	if err := plan.check(listed); err != nil {
		t.Fatalf("the rules as set: %v", err)
	}
	for name, changed := range map[string]string{
		"nothing":            "",
		"a missing block":    strings.Replace(listed, "ip daddr 10.0.0.0/8 "+refuse+"\n", "", 1),
		"an accept policy":   strings.Replace(listed, "policy drop", "policy accept", 1),
		"an early accept":    strings.Replace(listed, `oifname "lo" accept`, "accept", 1),
		"a second table":     listed + "table ip other {\n}\n",
		"no closing bracket": strings.TrimSuffix(strings.TrimSpace(listed), "}"),
	} {
		if plan.check(changed) == nil {
			t.Errorf("%s passed the check", name)
		}
	}
}

func TestTheBlocksComeBeforeWhatAccepts(t *testing.T) {
	rules := testPlan(t, nil, nil, nil).outRules()
	lastBlock, firstAccept := 0, len(rules)
	for i, r := range rules[1:] {
		if strings.HasPrefix(r, "ip daddr") && strings.HasSuffix(r, refuse) {
			lastBlock = i
		} else if strings.HasSuffix(r, "accept") && i < firstAccept {
			firstAccept = i
		}
	}
	if lastBlock > firstAccept {
		t.Errorf("rule %d accepts before block %d:\n%s", firstAccept, lastBlock, strings.Join(rules, "\n"))
	}
}
