// Command krater-gateway joins the two sides of a shell in a running job (docs/compute/shell.md): the member's krater CLI
// and the runner on the job's machine. Both come with a ticket, and Krater's portal says which session it belongs to.
//
// What goes through is ssh, so the gateway can't read it. It has no database, no key and no secret of its own.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/coder/websocket"
)

const (
	messageMost = 32 << 10         // the runner takes no larger one
	writeMost   = 30 * time.Second // for one message to a side that takes nothing
	askMost     = 10 * time.Second // for the portal's answer
	asksMost    = 32               // at the same time
	sidesMost   = 400              // connected at the same time
	closeMost   = 3 * time.Second
	graceMost   = time.Minute // after the time of a session, in case the runner didn't end it
)

type gateway struct {
	portal string
	http   *http.Client
	alone  time.Duration // how long one side waits for the other
	every  time.Duration // between the pings, which keep the proxies on the way from ending a quiet connection

	asks, sides chan struct{}
	stop        context.Context // the program ends

	mu       sync.Mutex
	sessions map[string]*session
}

// session is what waits for its other side, or has both.
type session struct {
	side   string // the first one's
	socket *websocket.Conn
	met    chan struct{} // closes when the other side came
	over   chan struct{} // closes when the first one's handler can go
}

func newGateway(portal string, stop context.Context) (*gateway, error) {
	at, err := url.Parse(portal)
	if err != nil || (at.Scheme != "http" && at.Scheme != "https") || at.Host == "" || strings.Trim(at.Path, "/") != "" || at.RawQuery != "" || at.User != nil {
		return nil, errors.New("KRATER_GATEWAY_PORTAL_URL must be the portal's address, like http://portal:8000")
	}
	return &gateway{portal: at.Scheme + "://" + at.Host, alone: 2 * time.Minute, every: 30 * time.Second, stop: stop,
		http: &http.Client{Timeout: askMost, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
		asks: make(chan struct{}, asksMost), sides: make(chan struct{}, sidesMost), sessions: map[string]*session{}}, nil
}

func (g *gateway) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { fmt.Fprintln(w, "ok") })
	mux.HandleFunc("GET /shell/v1/connect", func(w http.ResponseWriter, r *http.Request) { g.connect(w, r, "member") })
	mux.HandleFunc("GET /runner/v1/shell", func(w http.ResponseWriter, r *http.Request) { g.connect(w, r, "runner") })
	return mux
}

type accepted struct {
	Session string `json:"session"`
	EndsIn  int    `json:"ends_in"`
}

var (
	errRefused = errors.New("this ticket isn't valid any more")
	errAway    = errors.New("Krater doesn't answer now")
	ticketForm = regexp.MustCompile(`^[A-Za-z0-9_-]{20,200}$`)
	idForm     = regexp.MustCompile(`^[0-9a-f-]{36}$`)
	reasonForm = regexp.MustCompile(`^[a-z_]{1,20}$`)
)

// accept has the portal use up the ticket. What the portal says about a refusal goes nowhere.
func (g *gateway) accept(ctx context.Context, side, ticket string) (accepted, error) {
	var got accepted
	select {
	case g.asks <- struct{}{}:
		defer func() { <-g.asks }()
	default:
		return got, errAway
	}
	body, _ := json.Marshal(map[string]string{"side": side})
	r, err := http.NewRequestWithContext(ctx, http.MethodPost, g.portal+"/shell/v1/accept", bytes.NewReader(body))
	if err != nil {
		return got, errAway
	}
	r.Header.Set("Authorization", "Bearer "+ticket)
	r.Header.Set("Content-Type", "application/json")
	answer, err := g.http.Do(r)
	if err != nil {
		log.Printf("the portal doesn't answer") // the error names nothing secret, but it can be long
		return got, errAway
	}
	defer answer.Body.Close()
	if answer.StatusCode == http.StatusForbidden {
		return got, errRefused
	}
	if answer.StatusCode != http.StatusOK || json.NewDecoder(io.LimitReader(answer.Body, 4096)).Decode(&got) != nil ||
		!idForm.MatchString(got.Session) || got.EndsIn < 1 {
		log.Printf("the portal's answer can't be used (%d)", answer.StatusCode)
		return got, errAway
	}
	return got, nil
}

func (g *gateway) connect(w http.ResponseWriter, r *http.Request, side string) {
	ticket, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok || !ticketForm.MatchString(ticket) {
		http.Error(w, errRefused.Error(), http.StatusForbidden)
		return
	}
	if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") { // before the ticket is used up
		http.Error(w, "this address takes a WebSocket", http.StatusUpgradeRequired)
		return
	}
	select {
	case g.sides <- struct{}{}:
		defer func() { <-g.sides }()
	default:
		http.Error(w, "too many shells are open now", http.StatusServiceUnavailable)
		return
	}
	got, err := g.accept(r.Context(), side, ticket)
	if err != nil {
		code := http.StatusServiceUnavailable
		if errors.Is(err, errRefused) {
			code = http.StatusForbidden
		}
		http.Error(w, err.Error(), code)
		return
	}
	socket, err := websocket.Accept(w, r, &websocket.AcceptOptions{CompressionMode: websocket.CompressionDisabled})
	if err != nil {
		return // Accept answered
	}
	defer socket.CloseNow()
	socket.SetReadLimit(messageMost)
	g.join(got, side, socket)
}

// join waits for the other side, or joins with the one that waits. It returns when the session is over.
func (g *gateway) join(got accepted, side string, socket *websocket.Conn) {
	g.mu.Lock()
	first := g.sessions[got.Session]
	if first != nil && first.side != side {
		delete(g.sessions, got.Session)
		g.mu.Unlock()
		close(first.met)
		defer close(first.over)
		member, runner := first.socket, socket
		if side == "member" {
			member, runner = socket, first.socket
		}
		log.Printf("session %s: both sides are here", got.Session)
		g.copy(member, runner, time.Duration(got.EndsIn)*time.Second+graceMost)
		log.Printf("session %s: over", got.Session)
		return
	}
	// The same side again has a newer ticket, so nobody uses the older connection any more.
	own := &session{side: side, socket: socket, met: make(chan struct{}), over: make(chan struct{})}
	g.sessions[got.Session] = own
	g.mu.Unlock()
	if first != nil {
		go shut(first.socket, websocket.StatusPolicyViolation, "replaced")
	}
	// Nothing is read before the other side is here: what this one sends waits in its connection.
	timer := time.NewTimer(g.alone)
	defer timer.Stop()
	why, code := "failed", websocket.StatusNormalClosure
	select {
	case <-own.met:
		<-own.over
		return
	case <-timer.C:
	case <-g.stop.Done():
		why, code = "lost", websocket.StatusGoingAway
	}
	g.mu.Lock()
	if g.sessions[got.Session] == own {
		delete(g.sessions, got.Session)
	}
	g.mu.Unlock()
	select {
	case <-own.met: // it came in this moment
		<-own.over
	default:
		shut(socket, code, why)
	}
}

// ended is how one side's part ended.
type ended struct {
	member bool // it was the member's
	err    error
}

func (g *gateway) copy(member, runner *websocket.Conn, most time.Duration) {
	ctx, cancel := context.WithTimeout(context.Background(), most)
	defer cancel()
	ends := make(chan ended, 2)
	go func() { ends <- ended{true, pass(ctx, member, runner)} }()
	go func() { ends <- ended{false, pass(ctx, runner, member)} }()
	for _, socket := range []*websocket.Conn{member, runner} {
		go g.ping(ctx, socket)
	}
	toMember, toRunner := websocket.StatusGoingAway, websocket.StatusGoingAway
	why := "lost"
	select {
	case end := <-ends:
		var closed websocket.CloseError
		if errors.As(end.err, &closed) && closed.Code == websocket.StatusNormalClosure {
			if end.member {
				toRunner = websocket.StatusNormalClosure // the runner says "logout" to Krater
			} else if reasonForm.MatchString(closed.Reason) {
				toMember, why = websocket.StatusNormalClosure, closed.Reason
			}
		}
	case <-ctx.Done():
		toMember, why = websocket.StatusNormalClosure, "time"
	case <-g.stop.Done():
	}
	var both sync.WaitGroup
	both.Go(func() { shut(member, toMember, why) })
	both.Go(func() { shut(runner, toRunner, "") })
	both.Wait()
}

type sideError struct{ error }

// pass copies messages until one side is gone. Only what the side itself said comes back as a CloseError.
func pass(ctx context.Context, from, to *websocket.Conn) error {
	for {
		kind, data, err := from.Read(ctx)
		if err != nil {
			return err
		}
		if kind != websocket.MessageBinary {
			return sideError{errors.New("not a binary message")}
		}
		write, cancel := context.WithTimeout(ctx, writeMost)
		err = to.Write(write, websocket.MessageBinary, data)
		cancel()
		if err != nil {
			return errors.New("the other side takes nothing")
		}
	}
}

// ping: a missing answer ends nothing, for a side that has much to take answers late. A connection that is gone ends
// with its next write.
func (g *gateway) ping(ctx context.Context, socket *websocket.Conn) {
	for tick := time.NewTicker(g.every); ; {
		select {
		case <-ctx.Done():
			tick.Stop()
			return
		case <-tick.C:
			once, cancel := context.WithTimeout(ctx, g.every)
			_ = socket.Ping(once)
			cancel()
		}
	}
}

// shut closes with a reason, and doesn't wait long for the other end to agree.
func shut(socket *websocket.Conn, code websocket.StatusCode, why string) {
	done := make(chan struct{})
	go func() { _ = socket.Close(code, why); close(done) }()
	select {
	case <-done:
	case <-time.After(closeMost):
		_ = socket.CloseNow()
	}
}

func run() error {
	ctx, cancel := signal.NotifyContext(context.Background(), syscall.SIGTERM, os.Interrupt)
	defer cancel()
	g, err := newGateway(os.Getenv("KRATER_GATEWAY_PORTAL_URL"), ctx)
	if err != nil {
		return err
	}
	address := os.Getenv("KRATER_GATEWAY_LISTEN")
	if address == "" {
		address = ":8022"
	}
	server := &http.Server{Addr: address, Handler: g.handler(), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: time.Minute, MaxHeaderBytes: 16 << 10}
	failed := make(chan error, 1)
	go func() { failed <- server.ListenAndServe() }()
	log.Printf("listening on %s", address)
	select {
	case err := <-failed:
		return err
	case <-ctx.Done():
	}
	// Open sessions hear that the gateway ends. Shutdown doesn't wait for them, because their connections aren't HTTP any
	// more.
	last, stop := context.WithTimeout(context.Background(), 2*closeMost)
	defer stop()
	_ = server.Shutdown(last)
	for len(g.sides) > 0 && last.Err() == nil {
		time.Sleep(50 * time.Millisecond)
	}
	return nil
}

func main() {
	log.SetFlags(0)
	log.SetPrefix("krater-gateway: ")
	if err := run(); err != nil {
		log.Fatal(err)
	}
}
