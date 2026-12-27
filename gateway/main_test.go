package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"
)

const (
	sessionA = "11111111-1111-4111-8111-111111111111"
	sessionB = "22222222-2222-4222-8222-222222222222"
)

func ticket(name string) string { return name + strings.Repeat("x", 30) }

// portal is Krater's part: each ticket works once, for its own side.
type portal struct {
	mu      sync.Mutex
	tickets map[string]accepted // "side ticket"
	status  int                 // when set, the answer to everything
	asked   int
}

func (p *portal) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.asked++
	if p.status != 0 {
		w.WriteHeader(p.status)
		return
	}
	var body map[string]string
	_ = json.NewDecoder(r.Body).Decode(&body)
	key := body["side"] + " " + strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	got, ok := p.tickets[key]
	if r.URL.Path != "/shell/v1/accept" || r.Method != http.MethodPost || !ok {
		w.WriteHeader(http.StatusForbidden)
		return
	}
	delete(p.tickets, key)
	_ = json.NewEncoder(w).Encode(got)
}

type world struct {
	*testing.T
	portal *portal
	g      *gateway
	at     string
	stop   context.CancelFunc
	ctx    context.Context
}

func newWorld(t *testing.T) *world {
	p := &portal{tickets: map[string]accepted{
		"member " + ticket("m"): {sessionA, 60}, "runner " + ticket("r"): {sessionA, 60},
		"member " + ticket("m2"): {sessionB, 60}, "runner " + ticket("r2"): {sessionB, 60}, "runner " + ticket("r3"): {sessionA, 60},
	}}
	krater := httptest.NewServer(p)
	t.Cleanup(krater.Close)
	stop, cancel := context.WithCancel(context.Background())
	g, err := newGateway(krater.URL, stop)
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewServer(g.handler())
	t.Cleanup(server.Close)
	t.Cleanup(cancel)
	ctx, done := context.WithTimeout(context.Background(), 20*time.Second)
	t.Cleanup(done)
	return &world{t, p, g, server.URL, cancel, ctx}
}

func (w *world) dial(path, name string) (*websocket.Conn, int) {
	w.Helper()
	header := http.Header{}
	if name != "" {
		header.Set("Authorization", "Bearer "+ticket(name))
	}
	socket, answer, err := websocket.Dial(w.ctx, w.at+path, &websocket.DialOptions{HTTPHeader: header})
	if err != nil {
		if answer == nil {
			w.Fatal(err)
		}
		return nil, answer.StatusCode
	}
	w.Cleanup(func() { _ = socket.CloseNow() })
	return socket, answer.StatusCode
}

func (w *world) member(name string) *websocket.Conn {
	s, _ := w.dial("/shell/v1/connect", name)
	return w.here(s)
}
func (w *world) runner(name string) *websocket.Conn {
	s, _ := w.dial("/runner/v1/shell", name)
	return w.here(s)
}
func (w *world) here(s *websocket.Conn) *websocket.Conn {
	w.Helper()
	if s == nil {
		w.Fatal("not connected")
	}
	return s
}

func (w *world) send(s *websocket.Conn, data string) {
	w.Helper()
	if err := s.Write(w.ctx, websocket.MessageBinary, []byte(data)); err != nil {
		w.Fatal(err)
	}
}

func (w *world) hears(s *websocket.Conn, want string) {
	w.Helper()
	if _, got, err := s.Read(w.ctx); err != nil || string(got) != want {
		w.Fatalf("got %q, %v, not %q", got, err, want)
	}
}

func (w *world) ends(s *websocket.Conn, code websocket.StatusCode, why string) {
	w.Helper()
	_, _, err := s.Read(w.ctx)
	var closed websocket.CloseError
	if !errors.As(err, &closed) || closed.Code != code || closed.Reason != why {
		w.Errorf("it ended with %v, not %v %q", err, code, why)
	}
}

func TestTheTwoSidesOfASessionMeet(t *testing.T) {
	for _, memberFirst := range []bool{true, false} {
		w := newWorld(t)
		var member, runner *websocket.Conn
		if memberFirst {
			member = w.member("m")
			w.send(member, "early") // waits for the runner
			runner = w.runner("r")
		} else {
			runner = w.runner("r")
			member = w.member("m")
			w.send(member, "early")
		}
		w.hears(runner, "early")
		// Another session at the same time gets nothing of it.
		member2, runner2 := w.member("m2"), w.runner("r2")
		w.send(runner, "to one")
		w.send(runner2, "to two")
		w.hears(member2, "to two")
		w.hears(member, "to one")
		big := string(bytes.Repeat([]byte("x"), messageMost))
		w.send(member, big)
		runner.SetReadLimit(messageMost)
		w.hears(runner, big)
		// The runner's reason reaches the member.
		go func() { _ = runner.Close(websocket.StatusNormalClosure, "idle") }()
		w.ends(member, websocket.StatusNormalClosure, "idle")
		w.send(member2, "still there")
		w.hears(runner2, "still there")
		// The member's normal end is one for the runner.
		go func() { _ = member2.Close(websocket.StatusNormalClosure, "anything") }()
		w.ends(runner2, websocket.StatusNormalClosure, "")
	}
}

func TestASideThatIsLostEndsTheOther(t *testing.T) {
	w := newWorld(t)
	member, runner := w.member("m"), w.runner("r")
	_ = member.CloseNow()
	w.ends(runner, websocket.StatusGoingAway, "")
	member, runner = w.member("m2"), w.runner("r2")
	// A reason that Krater doesn't have isn't passed on.
	go func() { _ = runner.Close(websocket.StatusNormalClosure, "\x1b[31mrun this") }()
	w.ends(member, websocket.StatusGoingAway, "lost")
}

func TestNobodyGetsInWithoutATicketOfTheirSide(t *testing.T) {
	w := newWorld(t)
	for _, c := range []struct{ path, name string }{
		{"/shell/v1/connect", ""}, {"/shell/v1/connect", "none"}, {"/shell/v1/connect", "r"}, {"/runner/v1/shell", "m"},
	} {
		if s, code := w.dial(c.path, c.name); s != nil || code != http.StatusForbidden {
			t.Errorf("%v: %d", c, code)
		}
	}
	w.member("m")
	if s, code := w.dial("/shell/v1/connect", "m"); s != nil || code != http.StatusForbidden {
		t.Errorf("a second time: %d", code)
	}
	// Without a ticket, or without a WebSocket, the portal isn't asked.
	before := w.portal.asked
	w.dial("/shell/v1/connect", "")
	r, _ := http.NewRequest(http.MethodGet, w.at+"/runner/v1/shell", nil)
	r.Header.Set("Authorization", "Bearer "+ticket("r"))
	answer, err := http.DefaultClient.Do(r)
	if err != nil || answer.StatusCode != http.StatusUpgradeRequired || w.portal.asked != before {
		t.Errorf("%v %v, asked %d times more", answer, err, w.portal.asked-before)
	}
	w.runner("r") // so its ticket still works
}

func TestAPortalThatIsAwayLetsNobodyIn(t *testing.T) {
	w := newWorld(t)
	for _, status := range []int{500, 302, 204} {
		w.portal.mu.Lock()
		w.portal.status = status
		w.portal.mu.Unlock()
		if s, code := w.dial("/shell/v1/connect", "m"); s != nil || code != http.StatusServiceUnavailable {
			t.Errorf("%d: %d", status, code)
		}
	}
}

func TestOneSideAloneDoesNotWaitForLong(t *testing.T) {
	w := newWorld(t)
	w.g.alone = 50 * time.Millisecond
	w.ends(w.member("m"), websocket.StatusNormalClosure, "failed")
	w.g.mu.Lock()
	defer w.g.mu.Unlock()
	if len(w.g.sessions) != 0 {
		t.Error("the session is still known")
	}
}

func TestTheSameSideAgainTakesThePlace(t *testing.T) {
	w := newWorld(t)
	old := w.runner("r")
	runner := w.runner("r3")
	w.ends(old, websocket.StatusPolicyViolation, "replaced")
	member := w.member("m")
	w.send(member, "hello")
	w.hears(runner, "hello")
}

func TestTheTimeOfASessionEndsItHereToo(t *testing.T) {
	w := newWorld(t)
	member, runner := w.member("m"), w.runner("r")
	_ = member.CloseNow()
	_ = runner.CloseNow()
	member, runner = w.member("m2"), w.runner("r2")
	done := make(chan struct{})
	go func() { w.g.copy(member, runner, 50*time.Millisecond); close(done) }()
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Error("it goes on")
	}
}

func TestTheEndOfTheGatewayIsSaid(t *testing.T) {
	w := newWorld(t)
	member, runner := w.member("m"), w.runner("r")
	w.send(member, "x")
	w.hears(runner, "x")
	alone := w.member("m2")
	w.stop()
	w.ends(member, websocket.StatusGoingAway, "lost")
	w.ends(alone, websocket.StatusGoingAway, "lost")
}

func TestPingsKeepAQuietConnection(t *testing.T) {
	w := newWorld(t)
	w.g.every = 20 * time.Millisecond
	member, runner := w.member("m"), w.runner("r")
	go func() { time.Sleep(300 * time.Millisecond); w.send(runner, "after a while") }()
	w.hears(member, "after a while")
}

func TestThePortalsAddress(t *testing.T) {
	for _, bad := range []string{"", "portal:8000", "ftp://x", "http://", "http://x/path", "http://u:p@x"} {
		if _, err := newGateway(bad, context.Background()); err == nil {
			t.Errorf("%q was taken", bad)
		}
	}
}
