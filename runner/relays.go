package main

import (
	"maps"
	"slices"
	"time"
)

// The relay may be several servers (RelayConfig.More), when an admin of Krater has turned that on. Each has to pass the
// escape test by itself before a job uses it: one that doesn't refuse this site's networks would let a job reach them.
// relayServers is what the agent knows of them, by number. Agent.mu guards it.
type relayServers struct {
	order     []int             // what Krater wants, the first one first; nil: only server 0
	passed    map[int]bool      // the escape test held over it
	notBefore map[int]time.Time // the next test of one that didn't pass
	failed    int               // tests in a row that got no answer from the relay: the next one is over another server
	// One is to be tested. Krater hears that there is no disk, so no job comes while the test has its GPU.
	trying bool
	// A test over one server found a hole. One over a server that passed shows if it is this machine's own.
	recheck bool
}

// usable are the servers for a job: those that Krater named and that passed, or else any that passed.
func (r *relayServers) usable(c RelayConfig, named []int) []int {
	order := c.order(named)
	if len(r.passed) == 0 {
		return order
	}
	good := slices.DeleteFunc(slices.Clone(order), func(n int) bool { return !r.passed[n] })
	if len(good) == 0 {
		good = slices.Sorted(maps.Keys(r.passed))
	}
	return good
}

// untested is the next server that Krater wants and that no test has shown to hold.
func (r *relayServers) untested(c RelayConfig) (int, bool) {
	if len(c.More) == 0 {
		return 0, false
	}
	for _, n := range c.order(r.order) {
		if !r.passed[n] && !time.Now().Before(r.notBefore[n]) {
			return n, true
		}
	}
	return 0, false
}

// next is the server for a test of the sandbox itself: one that passed before, and after a test without an answer the
// others in turn, for the relay's first server may be the one that is away.
func (r *relayServers) next(c RelayConfig) int {
	var order []int
	for _, n := range slices.Sorted(slices.Values(c.order(r.order))) {
		if r.passed[n] {
			order = append(order, n)
		}
	}
	for _, n := range slices.Sorted(slices.Values(c.order(r.order))) {
		if !r.passed[n] && !time.Now().Before(r.notBefore[n]) {
			order = append(order, n)
		}
	}
	if len(order) == 0 {
		return r.usable(c, nil)[0]
	}
	return order[r.failed%len(order)]
}

func (r *relayServers) pass(n int) {
	if r.passed == nil {
		r.passed = map[int]bool{}
	}
	r.passed[n] = true
}

func (r *relayServers) wait(n int, d time.Duration) {
	if r.notBefore == nil {
		r.notBefore = map[int]time.Time{}
	}
	r.notBefore[n] = time.Now().Add(d)
}

// quiet says if every machine has told Krater that it has no room, since a server is to be tested. a.mu is held.
func (a *Agent) quiet() bool {
	if !a.relays.trying {
		a.relays.trying = true
		for _, m := range a.machines {
			m.saying, m.told = false, false
		}
		go a.wake()
		return false
	}
	return !slices.ContainsFunc(a.machines, func(m *machine) bool { return !m.told })
}

// serverTested notes the result of the escape test over a server that no job uses yet. Whatever it is, the jobs that run
// go on: they are on servers that passed. a.mu is held.
func (a *Agent) serverTested(server, code int, stopped bool) {
	number := server + 1 // for people
	switch {
	case stopped:
		return // the partner's own use came first: again when that is over
	case code == 0:
		a.relays.pass(server)
		a.relayAway, a.relays.failed = false, 0
		logf("the sandbox holds over the relay's server %d too: jobs can use it", number)
	case code == ExitNoRelay, code == ExitNoInternet, code == ExitNotReady, code == ExitInterrupted:
		a.relays.wait(server, testAgain)
		a.relays.failed++
		a.proveAt = time.Now().Add(relayAgain) // over another server, if none answers now
		logf("the relay's server %d didn't answer the escape test: jobs don't use it. The next test is in %s", number, testAgain)
	default:
		a.relays.wait(server, proveAgain)
		a.relays.recheck, a.proveAt = true, time.Now()
		logf("THE ESCAPE TEST FAILED over the relay's server %d, so no job uses it. The lines above say why. The next test is in an hour", number)
	}
	a.relays.trying = false
}
