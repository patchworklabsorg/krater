package main

import (
	"crypto/rand"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Production's Krater can lend this machine to staging's, which has an agent of its own here (docs/compute/partner.md
// "Shared with staging"). This agent only asks: a helper that runs as root starts and stops the other one. Each ask has
// a new id, and an answer counts only with the id of the last ask. So "home" always means now.

// lendAnswer is what the helper says. Without the file no other agent is here.
const lendAnswer = "/var/lib/krater-agent-share/answer"

const (
	saysLent = "it is lent to staging" // setup-machine.sh lets an update go on with this one
	saysBack = "staging gives it back"

	// lendFor is how long a loan goes on without a word from Krater. A deploy takes minutes.
	lendFor = time.Hour
	// lendEnds is how long before the end of the site's window it ends: staging's jobs save too, and may take
	// setup-machine.sh's TimeoutStopSec.
	lendEnds = 7 * time.Minute
	// lendRenew is how often the ask is renewed. The helper ends a loan whose ask is older than 150 seconds.
	lendRenew = 30 * time.Second
	// lendAgain is the wait after a loan that ended here, for example because a person stopped staging's agent.
	lendAgain = 10 * time.Minute
)

// What Krater hears of it (pollRequest.Loan).
const (
	loanHome      = "home"
	loanLeaving   = "leaving" // this agent's jobs still save
	loanLent      = "lent"
	loanReturning = "returning"
)

// loan is under Agent.mu.
type loan struct {
	path    string // of the answer
	here    bool   // there is a helper
	id      string // of the last ask; blank: none since this agent started
	lend    bool   // what it asked for
	renewed time.Time
	notTill time.Time
	state   string
}

func (a *Agent) askPath() string { return filepath.Join(a.State, "lend") }

// The ask is on the disk before it counts: one that can't be written leaves the machine without jobs, and is tried again.
func (a *Agent) askLoan(lend bool) {
	raw := make([]byte, 8)
	if _, err := rand.Read(raw); err != nil {
		return
	}
	id, word := hex.EncodeToString(raw), " home\n"
	if lend {
		word = " lend\n"
	}
	if err := writeFile(a.askPath(), []byte(id+word)); err != nil {
		logf("the machine can't be lent or taken back: %v", err)
		return
	}
	a.loan.id, a.loan.lend, a.loan.renewed = id, lend, time.Now()
}

// lending goes on with a loan, and returns why no job may be here because of it. `why` is another reason: then the
// machine isn't lent either. The partner's own use comes before both Kraters.
func (a *Agent) lending(why string, now time.Time) string {
	data, err := os.ReadFile(a.loan.path)
	a.mu.Lock()
	defer a.mu.Unlock()
	l := &a.loan
	if a.loan.path == "" || os.IsNotExist(err) {
		*l = loan{path: l.path}
		return ""
	}
	l.here = true
	id, word, _ := strings.Cut(strings.TrimSpace(string(data)), " ")
	if err != nil || id != l.id || l.id == "" {
		word = "" // not about the last ask
	}
	if l.lend && word == loanHome { // the helper ended it
		l.lend, l.notTill = false, now.Add(lendAgain)
		logf("the loan to staging ended on the machine")
	}
	if why == "" && a.toLend(now) && !now.Before(l.notTill) {
		switch {
		case l.lend:
			l.state = loanLent
			if now.Sub(l.renewed) >= lendRenew && os.Chtimes(a.askPath(), time.Time{}, time.Now()) == nil {
				l.renewed = now
			}
		// Only when no job, test or download is here, and none can begin: busy says so since the last look.
		case a.busy == saysLent && a.idle() && !a.proving && a.ahead.coming == "":
			a.askLoan(true)
		default:
			l.state = loanLeaving
		}
		return saysLent
	}
	if l.lend || l.id == "" {
		a.askLoan(false)
		word = ""
	}
	if word == loanHome {
		l.state = loanHome
		return ""
	}
	l.state = loanReturning
	return saysBack
}

// toLend: Krater lends all of the machine's kinds of GPU, and the site's window is open for long enough. a.mu is held.
func (a *Agent) toLend(now time.Time) bool {
	for _, m := range a.machines {
		if m.lendTill.IsZero() || !now.Before(m.lendTill) || !now.Add(lendEnds).Before(m.stopBy) {
			return false
		}
	}
	return len(a.machines) > 0
}
