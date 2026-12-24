package main

import (
	"bytes"
	"context"
	"log"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func logged(t *testing.T) *bytes.Buffer {
	var said bytes.Buffer
	log.SetOutput(&said)
	t.Cleanup(func() { log.SetOutput(os.Stderr) })
	return &said
}

func TestAMachineGetsItsOwnTokenOnItsFirstPoll(t *testing.T) {
	said, k, h := logged(t), newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	if wait := a.poll(context.Background(), a.machines[0]); wait != pollEvery {
		t.Errorf("the next poll in %s", wait)
	}
	m := a.machines[0]
	if len(a.held(nil)) != 1 || k.own[m.ID] != sha(m.token) || k.asSite != 0 {
		t.Errorf("no job in the same turn, or not with its own token: %+v", k.own)
	}
	a.pollAll()
	if k.asked != 1 {
		t.Errorf("asked %d times", k.asked)
	}
	path := a.tokenPath(m)
	if info, err := os.Stat(path); err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0o600) {
		t.Errorf("others can read the token: %v %v", info, err)
	}
	if text := said.String(); strings.Contains(text, m.token) || strings.Contains(text, sha(m.token)) || !strings.Contains(text, fingerprint(m.token)) {
		t.Errorf("the log has the token, or no fingerprint:\n%s", text)
	}

	again := againAgent(t, k, h, a.Config, a.State)
	again.pollAll()
	if again.machines[0].token != m.token || k.asked != 1 {
		t.Error("the next agent doesn't use the same token")
	}
}

func TestEachMachineOfAHostHasItsOwnToken(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{gpus: []GPU{gpu(1, "A"), gpu(2, "B")}}
	a := newAgent(t, k, h)
	a.pollAll()
	if len(a.machines) != 2 || len(k.own) != 2 || a.machines[0].token == a.machines[1].token {
		t.Errorf("%+v", k.own)
	}
}

func TestAnAnswerThatGotLostLocksNoMachineOut(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	m := a.machines[0]
	k.own[m.ID] = sha(m.token) // Krater has it, and the agent never heard so
	m.onSiteToken = true
	a.pollAll()
	if len(k.polls) != 1 || k.asSite != 0 || m.onSiteToken {
		t.Errorf("%d polls, %d with the site's token", len(k.polls), k.asSite)
	}
}

func TestAnOlderKraterStillGivesJobs(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.old = true
	running(t, a, k, h, k.job(job1, 0))
	k.set(func() { k.old = false }) // the update
	a.pollAll()
	if k.own[a.machines[0].ID] == "" {
		t.Error("no token of its own after Krater's update")
	}
	k.set(func() { k.old = true }) // and back
	seen := len(k.seen())
	if wait := a.poll(context.Background(), a.machines[0]); wait != pollEvery || len(k.seen()) != seen+1 {
		t.Errorf("a Krater that went back a release: the next poll in %s", wait)
	}
	k.set(func() { k.old = false })
	a.pollAll()
	if h.process(job1).stopped || a.machines[0].onSiteToken {
		t.Error("the job didn't live through it, or the machine stays with the site's token")
	}
}

func TestAQuestionThatFailsCostsNoJob(t *testing.T) {
	for _, status := range []int{500, 429, 403, 422} {
		k, h := newPollKrater(t), &fakeHost{}
		a := newAgent(t, k, h)
		k.askFails, k.answer.Jobs = status, []assignment{k.job(job1, 0)}
		if wait := a.poll(context.Background(), a.machines[0]); wait != pollEvery || len(a.held(nil)) != 1 {
			t.Errorf("%d: the next poll in %s, with %d jobs", status, wait, len(a.held(nil)))
		}
		k.set(func() { k.askFails = 0 })
		a.pollAll()
		if k.own[a.machines[0].ID] == "" || a.machines[0].onSiteToken {
			t.Errorf("%d: no token of its own once Krater answers again", status)
		}
	}
}

func TestAMachineThatWaitsForAnAdminSaysSoOnce(t *testing.T) {
	said, k, h := logged(t), newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.newcomer = tokenWaiting
	for range 3 {
		if wait := a.poll(context.Background(), a.machines[0]); wait != pollEvery {
			t.Errorf("the next poll in %s", wait)
		}
	}
	m := a.machines[0]
	if text := said.String(); strings.Count(text, "WAITS FOR AN ADMIN") != 1 || !strings.Contains(text, fingerprint(m.token)) {
		t.Errorf("the log:\n%s", text)
	}
	k.set(func() { k.own[m.ID] = sha(m.token) }) // the admin's yes
	seen := k.asSite
	a.pollAll()
	if k.asSite != seen || m.onSiteToken {
		t.Error("it goes on with the site's token")
	}
}

func TestAfterACancelTheMachineAsksWithANewToken(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	a.pollAll()
	m := a.machines[0]
	old := m.token
	k.set(func() { k.cancels[sha(old)], k.newcomer = true, tokenWaiting; delete(k.own, m.ID) })
	a.pollAll()
	if kept, _ := os.ReadFile(a.tokenPath(m)); m.token == old || strings.TrimSpace(string(kept)) != m.token || !m.onSiteToken {
		t.Error("no new token, or not kept")
	}
	next := m.token
	a.pollAll()
	if m.token != next {
		t.Error("another token at each poll")
	}
}

func TestAMachineThatSomebodyElseHasTakenGetsNothing(t *testing.T) {
	said, k, h := logged(t), newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	k.own[a.machines[0].ID] = sha("another agent's")
	k.answer.Jobs = []assignment{k.job(job1, 0)}
	if wait := a.poll(context.Background(), a.machines[0]); wait != pollRefused || len(a.held(nil)) != 0 {
		t.Errorf("the next poll in %s", wait)
	}
	if !strings.Contains(said.String(), "WITH ANOTHER TOKEN") {
		t.Errorf("the log:\n%s", said)
	}
}

func TestATokenFileThatCantBeReadStopsTheAgent(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	if err := os.WriteFile(filepath.Join(a.State, "tokens", a.machines[0].ID), []byte("\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	b := &Agent{Config: a.Config, Token: siteToken, State: a.State, HTTP: k.Client(), Host: h}
	if err := b.Setup(); err == nil || !strings.Contains(err.Error(), "holds something else") {
		t.Errorf("%v", err)
	}
}

func TestTheFingerprintIsTheOneKraterShows(t *testing.T) {
	if got := fingerprint("a-token"); got != "1f60 76e3 a47b a1de" { // tests/partner/test_machine_tokens.py has the same pair
		t.Error(got)
	}
}
