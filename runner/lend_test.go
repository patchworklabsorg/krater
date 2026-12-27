package main

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// lender stands in for setup-machine.sh's helper: it answers only when the test says so.
type lender struct {
	t *testing.T
	a *Agent
}

func newLender(t *testing.T, k *pollKrater, h *fakeHost) (*lender, *Agent) {
	a := newAgent(t, k, h)
	a.loan.path = filepath.Join(t.TempDir(), "answer")
	l := &lender{t, a}
	l.write("none home")
	return l, a
}

func (l *lender) write(text string) {
	if err := os.WriteFile(l.a.loan.path, []byte(text+"\n"), 0o644); err != nil {
		l.t.Fatal(err)
	}
}

func (l *lender) asked() (id, word string) {
	data, err := os.ReadFile(l.a.askPath())
	if err != nil {
		return "", ""
	}
	id, word, _ = strings.Cut(strings.TrimSpace(string(data)), " ")
	return id, word
}

func (l *lender) answers(word string) { id, _ := l.asked(); l.write(id + " " + word) }

// home is a machine that has begun, and is free for jobs.
func (l *lender) home() {
	l.t.Helper()
	l.a.lookAround()
	l.answers(loanHome)
	l.a.lookAround()
	l.want("", loanHome)
}

func (l *lender) want(busy, state string) {
	l.t.Helper()
	l.a.mu.Lock()
	defer l.a.mu.Unlock()
	if l.a.busy != busy || l.a.loan.state != state {
		l.t.Fatalf("busy %q and loan %q, not %q and %q", l.a.busy, l.a.loan.state, busy, state)
	}
}

func TestAMachineWithoutAHelperIsNeverLent(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	k.answer.Lend = true
	a := newAgent(t, k, h)
	a.loan.path = filepath.Join(t.TempDir(), "answer")
	a.pollAll()
	a.lookAround()
	a.pollAll()
	if p := k.last(); p.Loan != "" || !p.Available {
		t.Errorf("it says %q, available %v", p.Loan, p.Available)
	}
	if _, err := os.Stat(a.askPath()); err == nil {
		t.Error("it asks for something")
	}
}

func TestAnAgentThatStartsTakesNoJobBeforeTheMachineIsBack(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	a.lookAround()
	l.want(saysBack, loanReturning) // also with the helper's "none home", which was said to no ask
	if _, word := l.asked(); word != "home" {
		t.Fatalf("it asks %q", word)
	}
	l.answers(loanReturning)
	a.lookAround()
	l.want(saysBack, loanReturning)
	l.answers(loanHome)
	a.lookAround()
	l.want("", loanHome)
}

func TestALoanFromTheOrderToTheReturn(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	homeID, _ := l.asked()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	a.lookAround()
	l.want(saysLent, loanLeaving)
	if id, _ := l.asked(); id != homeID {
		t.Fatal("it asks before it says that it takes no jobs")
	}
	a.lookAround()
	id, word := l.asked()
	if word != "lend" || id == homeID {
		t.Fatalf("it asks %q", word)
	}
	a.lookAround()
	l.want(saysLent, loanLent)
	a.pollAll()
	if p := k.last(); p.Available || p.Loan != loanLent || p.Use != nil {
		t.Errorf("a lent machine says %+v", p)
	}
	k.set(func() { k.answer.Lend = false })
	a.pollAll()
	a.lookAround()
	l.want(saysBack, loanReturning)
	back, word := l.asked()
	if word != "home" || back == id {
		t.Fatalf("it asks %q", word)
	}
	for _, old := range []string{homeID + " home", id + " home", id + " lent", back + " returning", "home", ""} {
		l.write(old)
		a.lookAround()
		l.want(saysBack, loanReturning)
	}
	l.answers(loanHome)
	a.lookAround()
	l.want("", loanHome)
}

// An admin can lend a machine that works.
func TestJobsSaveBeforeTheMachineIsLent(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	running(t, a, k, h, k.job(job1, 0))
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	for range 3 {
		a.lookAround()
		l.want(saysLent, loanLeaving)
	}
	p := h.process(job1)
	h.set(func() {
		if !p.stopped {
			t.Error("the job wasn't asked to save")
		}
	})
	p.exit <- ExitInterrupted
	until(t, "the job is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	a.lookAround()
	if _, word := l.asked(); word != "lend" {
		t.Errorf("it asks %q", word)
	}
}

func TestATestThatRunsHoldsALoanBack(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	a.mu.Lock()
	a.proving = true
	a.mu.Unlock()
	a.lookAround()
	a.lookAround()
	l.want(saysLent, loanLeaving)
	a.mu.Lock()
	a.proving = false
	a.mu.Unlock()
	a.lookAround()
	if _, word := l.asked(); word != "lend" {
		t.Errorf("after the test it asks %q", word)
	}
}

func TestWhatEndsALoanWithoutKrater(t *testing.T) {
	for name, end := range map[string]func(*lender){
		"the partner's pause": func(l *lender) {
			if err := os.WriteFile(filepath.Join(l.a.State, "pause"), nil, 0o600); err != nil {
				l.t.Fatal(err)
			}
		},
		"no word from Krater for an hour": func(l *lender) { l.a.machines[0].lendTill = time.Now() },
		"the end of the site's window":    func(l *lender) { l.a.machines[0].stopBy = time.Now().Add(lendEnds - time.Second) },
	} {
		t.Run(name, func(t *testing.T) {
			k, h := newPollKrater(t), &fakeHost{}
			l, a := newLender(t, k, h)
			l.home()
			k.set(func() { k.answer.Lend = true })
			a.pollAll()
			for range 3 {
				a.lookAround()
			}
			l.want(saysLent, loanLent)
			end(l)
			a.lookAround()
			if _, word := l.asked(); word != "home" {
				t.Errorf("it asks %q", word)
			}
			if a.busy == "" || a.busy == saysLent {
				t.Errorf("busy is %q", a.busy)
			}
		})
	}
}

func TestADeployOfKratersEndsNoLoan(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	for range 3 {
		a.lookAround()
	}
	k.set(func() { k.status = 502 })
	a.pollAll()
	a.lookAround()
	l.want(saysLent, loanLent)
}

func TestALoanThatTheHelperEndsWaitsForTheNext(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	for range 3 {
		a.lookAround()
	}
	l.answers(loanHome)
	a.lookAround()
	l.want("", loanHome)
	a.pollAll()
	a.lookAround()
	l.want("", loanHome)
	a.mu.Lock()
	a.loan.notTill = time.Now()
	a.mu.Unlock()
	a.lookAround()
	l.want(saysLent, loanLeaving)
}

func TestALoanIsRenewed(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	for range 3 {
		a.lookAround()
	}
	old := time.Now().Add(-time.Hour)
	if err := os.Chtimes(a.askPath(), old, old); err != nil {
		t.Fatal(err)
	}
	a.mu.Lock()
	a.loan.renewed = time.Now().Add(-lendRenew)
	a.mu.Unlock()
	a.lookAround()
	info, err := os.Stat(a.askPath())
	if err != nil || time.Since(info.ModTime()) > time.Minute {
		t.Errorf("the ask is from %v (%v)", info.ModTime(), err)
	}
}

// No test of the sandbox runs on GPUs that staging has.
func TestALentMachineRunsNoTest(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	l, a := newLender(t, k, h)
	l.home()
	k.set(func() { k.answer.Lend = true })
	a.pollAll()
	for range 3 {
		a.lookAround()
	}
	l.want(saysLent, loanLent)
	a.mu.Lock()
	a.proven, a.proveAt = false, time.Time{}
	a.mu.Unlock()
	a.prove(context.Background())
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.proving {
		t.Error("a test runs")
	}
}

func TestTheSetupScriptKnowsALentMachine(t *testing.T) {
	script, err := os.ReadFile("setup-machine.sh")
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(saysLent, "it is lent") || !strings.Contains(string(script), "-e '^it is lent'") {
		t.Error("an update would wait for as long as the machine is lent")
	}
}
