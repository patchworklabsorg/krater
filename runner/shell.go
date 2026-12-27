package main

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/crypto/ssh"
)

// A shell in a running job (docs/compute/shell.md). A member's ssh talks to a small ssh server in the job's sandbox, the
// helper (shell_linux.go). This file is what is between them on the host: it copies bytes, and reads none of them.
//
//	member's ssh ── krater CLI ── gateway ── this file (host) ── one socket pair ── helper ── terminal ── shell
//
// The job runs as the same user as the helper, so it can end it or answer in its place. Nothing that comes from the
// sandbox is trusted, and every limit that counts is kept here: the time, the bytes, and Krater's word that the session
// may go on.

const (
	shellPath      = "/runner/v1/shell" // of the gateway, on Krater's own address
	shellFrameMost = 32 << 10
	shellRate      = 1 << 20 // bytes in a second, both ways together. This way out isn't the relay's, so it has its own limits
	shellDialMax   = 20 * time.Second
)

// Variables for the tests.
var (
	shellSilence   = 2 * time.Minute  // without an answer from Krater, a session ends
	shellWriteMost = 30 * time.Second // the longest that either side may take no byte
	shellStray     = 1 << 20          // bytes from the sandbox that belong to no session, before it isn't listened to any more
)

// ShellInfo is in the answer to /start for a job that may have a shell.
type ShellInfo struct {
	Offered bool `json:"offered"`
}

// ShellReply is in the answer to each heartbeat of such a job: the session that should be open now, or none.
type ShellReply struct {
	Session *ShellSession `json:"session"`
}

// ShellSession is one session, as Krater allowed it.
type ShellSession struct {
	ID          string   `json:"id"`
	Ticket      string   `json:"ticket"` // for the gateway, once. Never logged
	Keys        []string `json:"keys"`   // the member's public keys; the helper takes no other
	EndsIn      int      `json:"ends_in"`
	IdleSeconds int      `json:"idle_seconds"`
	MaxBytes    int64    `json:"max_bytes"`
}

// Why a session ended, as Krater keeps it.
const (
	shellLogout    = "logout"     // the member left
	shellIdle      = "idle"       // nothing typed
	shellTime      = "time"       // its time was up
	shellBytes     = "bytes"      // it moved all the bytes that it may
	shellRevoked   = "revoked"    // Krater said so: someone ended it, or the member lost access
	shellNoContact = "no_contact" // Krater couldn't be reached
	shellJobEnded  = "job_ended"
	shellLost      = "lost"   // the connection broke
	shellFailed    = "failed" // it never got to a shell
)

// --- the channel ---

// A frame is its kind, the session's number, a length and the data.
const (
	frameHello  = 'h' // from the helper, once: it is there
	frameOpen   = 'o' // to the helper: a session begins
	frameData   = 'd' // the session's bytes, both ways
	frameClose  = 'c' // it ended. From the helper with a reason
	frameNotice = 'n' // to the helper: a line for the member's terminal
)

const frameHeader = 7

type shellFrame struct {
	kind    byte
	session uint32
	data    []byte
}

var errFrame = errors.New("a frame that can't be read")

func writeFrame(w io.Writer, f shellFrame) error {
	if len(f.data) > shellFrameMost {
		return errFrame
	}
	out := make([]byte, frameHeader, frameHeader+len(f.data))
	out[0] = f.kind
	binary.BigEndian.PutUint32(out[1:], f.session)
	binary.BigEndian.PutUint16(out[5:], uint16(len(f.data)))
	_, err := w.Write(append(out, f.data...))
	return err
}

func readFrame(r io.Reader) (shellFrame, error) {
	var head [frameHeader]byte
	if _, err := io.ReadFull(r, head[:]); err != nil {
		return shellFrame{}, err
	}
	f := shellFrame{kind: head[0], session: binary.BigEndian.Uint32(head[1:])}
	size := int(binary.BigEndian.Uint16(head[5:]))
	if size > shellFrameMost || !strings.ContainsRune("hodcn", rune(f.kind)) {
		return shellFrame{}, errFrame
	}
	f.data = make([]byte, size)
	_, err := io.ReadFull(r, f.data)
	return f, err
}

// shellOpen is the data of frameOpen.
type shellOpen struct {
	HostKey     []byte     `json:"host_key"` // an ed25519 seed
	Keys        []string   `json:"keys"`
	IdleSeconds int        `json:"idle_seconds"`
	Job         jobCommand `json:"job"` // its environment, for the shell; no command
}

// jobCommand is what a program of the image's needs to run as the job's: the guard leaves it for the command.
type jobCommand struct {
	Command string   `json:"command"`
	Env     []string `json:"env"`
	Driver  bool     `json:"driver"` // the GPU driver's libraries are there
}

// --- the host's side ---

// shellHost has the shell of one job, over all the starts of its sandbox.
type shellHost struct {
	api  *API
	seed []byte
	key  string // the public host key, as a line

	mu      sync.Mutex
	heardAt time.Time
	channel *shellChannel // of the sandbox that runs now
	session *shellSession // the one that is open
	number  uint32
	last    string // the session that ended last: a late answer of Krater's doesn't start it again
	reports sync.WaitGroup
}

func newShellHost(api *API) (*shellHost, error) {
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	key, err := ssh.NewPublicKey(public)
	if err != nil {
		return nil, err
	}
	return &shellHost{api: api, seed: private.Seed(), key: strings.TrimSpace(string(ssh.MarshalAuthorizedKey(key))), heardAt: time.Now()}, nil
}

// beat is what each heartbeat says: whether a session could begin, and the key that the member's ssh must find.
func (h *shellHost) beat() map[string]any {
	if h == nil {
		return nil
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return map[string]any{"ready": h.channel != nil && h.channel.isReady(), "host_key": h.key}
}

// heard carries out Krater's answer: at most one session is open, and only one that Krater names.
func (h *shellHost) heard(reply *Reply) {
	if h == nil {
		return
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	h.heardAt = time.Now()
	var want *ShellSession
	if reply.Shell != nil && !reply.Stop {
		want = reply.Shell.Session
	}
	if now := h.session; now != nil {
		if want != nil && want.ID == now.info.ID {
			return
		}
		now.end(shellRevoked)
		h.session = nil
	}
	if want == nil || want.ID == "" || want.ID == h.last || want.Ticket == "" {
		return
	}
	if h.channel == nil || !h.channel.isReady() {
		return // Krater names it again at the next heartbeat
	}
	h.number++
	s := &shellSession{host: h, info: *want, number: h.number, channel: h.channel, over: make(chan struct{})}
	h.session, h.last = s, want.ID
	h.channel.use(s)
	h.reports.Add(1)
	go func() {
		defer h.reports.Done()
		s.run()
		h.mu.Lock()
		if h.session == s {
			h.session = nil
		}
		h.mu.Unlock()
		s.channel.use(nil)
	}()
}

// openBeat is how often the runner asks while a shell is open, so that a member who loses access loses it soon.
const openBeat = 15 * time.Second

// beatEvery is the time to the next heartbeat: the job's own, unless a shell is open.
func (h *shellHost) beatEvery(jobs time.Duration) time.Duration {
	if h == nil {
		return jobs
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.session == nil {
		return jobs
	}
	return min(jobs, openBeat)
}

func (h *shellHost) silentFor() time.Duration {
	h.mu.Lock()
	defer h.mu.Unlock()
	return time.Since(h.heardAt)
}

// attach is called when the sandbox runs the job's command, with the runner's end of the pair.
func (h *shellHost) attach(conn net.Conn, job jobCommand) {
	c := &shellChannel{conn: conn, job: job, seed: h.seed}
	h.mu.Lock()
	h.channel = c
	h.mu.Unlock()
	go c.listen()
}

// detach ends the session with its sandbox.
func (h *shellHost) detach() {
	if h == nil {
		return
	}
	h.mu.Lock()
	channel, session := h.channel, h.session
	h.channel, h.session = nil, nil
	h.mu.Unlock()
	if session != nil {
		session.end(shellJobEnded)
	}
	if channel != nil {
		channel.conn.Close()
	}
}

// notice writes a line to the member's terminal, if one is open.
func (h *shellHost) notice(text string) {
	if h == nil {
		return
	}
	h.mu.Lock()
	s := h.session
	h.mu.Unlock()
	if s != nil {
		_ = s.channel.send(shellFrame{frameNotice, s.number, []byte(truncate(text, 1000))})
	}
}

// wait is for the reports of the sessions that ended, while Krater still takes this job's token.
func (h *shellHost) wait(most time.Duration) {
	if h == nil {
		return
	}
	done := make(chan struct{})
	go func() { h.reports.Wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(most):
	}
}

// shellChannel is the runner's end of the socket pair with one sandbox.
type shellChannel struct {
	conn net.Conn
	job  jobCommand
	seed []byte

	writing sync.Mutex
	mu      sync.Mutex
	ready   bool
	broken  bool
	stray   int
	session *shellSession
}

func (c *shellChannel) isReady() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.ready && !c.broken
}

func (c *shellChannel) use(s *shellSession) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.session = s
}

func (c *shellChannel) send(f shellFrame) error {
	c.writing.Lock()
	defer c.writing.Unlock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(shellWriteMost)) // a job can hold its helper still
	return writeFrame(c.conn, f)
}

// listen reads what comes out of the sandbox until something is wrong with it, and then never again. A file that comes
// with a message is dropped by the kernel, because nothing here asks for one.
func (c *shellChannel) listen() {
	err := c.read()
	c.mu.Lock()
	c.broken = true
	s := c.session
	c.mu.Unlock()
	c.conn.Close()
	gone := errors.Is(err, io.EOF) || errors.Is(err, net.ErrClosed) || errors.Is(err, io.ErrClosedPipe) || errors.Is(err, syscall.ECONNRESET)
	if s != nil {
		if gone { // most likely the whole sandbox ended: detach comes in a moment and says so
			select {
			case <-s.over:
			case <-time.After(3 * time.Second):
			}
		}
		s.end(shellFailed)
	}
	if !gone {
		journalf("the job's shell is off from now on: %v", oneLine(err))
	}
}

func (c *shellChannel) read() error {
	for {
		f, err := readFrame(c.conn)
		if err != nil {
			return err
		}
		c.mu.Lock()
		first := !c.ready
		c.ready = true
		s := c.session
		if s != nil && s.number != f.session {
			s = nil
		}
		if s == nil && !first {
			// The rest of a session that ended; or a job that keeps the runner busy, outside of its own limits.
			if c.stray += frameHeader + len(f.data); c.stray > shellStray {
				c.mu.Unlock()
				return errors.New("the job sends what nobody asked for")
			}
		}
		c.mu.Unlock()
		switch {
		case first != (f.kind == frameHello), !first && f.kind != frameData && f.kind != frameClose:
			return errFrame
		case s == nil:
		case f.kind == frameData:
			s.toMember(f.data)
		case f.kind == frameClose:
			why := shellLogout
			if string(f.data) == shellIdle || string(f.data) == shellFailed {
				why = string(f.data)
			}
			s.end(why)
		}
	}
}

// shellSession is one session, from Krater's word to the report of its end.
type shellSession struct {
	host    *shellHost
	info    ShellSession
	number  uint32
	channel *shellChannel

	once sync.Once
	why  string
	over chan struct{}

	mu       sync.Mutex
	socket   *websocket.Conn
	started  time.Time
	typed    time.Time // when the member's side last sent anything
	in, out  int64     // from the member, to the member
	nextFree time.Time // of the rate
}

func (s *shellSession) end(why string) { s.once.Do(func() { s.why = why; close(s.over) }) }

func (s *shellSession) run() {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go func() { // what ends it also ends what waits for the network
		select {
		case <-s.over:
			time.AfterFunc(time.Second, cancel) // time for the last bytes
		case <-ctx.Done():
		}
	}()
	s.started = time.Now()
	if err := s.connect(ctx); err != nil {
		journalf("a shell session didn't start: %v", oneLine(err))
		s.end(shellFailed)
	} else {
		go s.fromMember(ctx)
		s.watch()
	}
	_ = s.channel.send(shellFrame{frameClose, s.number, nil})
	s.mu.Lock()
	socket, in, out := s.socket, s.in, s.out
	s.mu.Unlock()
	if socket != nil {
		_ = socket.Close(websocket.StatusNormalClosure, s.why) // the CLI says it to the member
	}
	report, stop := context.WithTimeout(context.Background(), time.Minute)
	defer stop()
	if err := retryWithin(report, 45*time.Second, 5*time.Second, func() error {
		return s.host.api.ShellEnded(report, s.info.ID, s.why, in, out)
	}); err != nil {
		journalf("Krater didn't hear that a shell session ended: %v", oneLine(err))
	}
}

func (s *shellSession) connect(ctx context.Context) error {
	open, err := json.Marshal(shellOpen{HostKey: s.channel.seed, Keys: s.info.Keys, IdleSeconds: s.info.IdleSeconds, Job: s.channel.job})
	if err != nil {
		return err
	}
	dialing, cancel := context.WithTimeout(ctx, shellDialMax)
	defer cancel()
	// Always at the address that this job's runner has: Krater's answer can't send it elsewhere.
	client := &http.Client{Transport: s.host.api.HTTP.Transport, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	socket, answer, err := websocket.Dial(dialing, strings.TrimRight(s.host.api.BaseURL, "/")+shellPath, &websocket.DialOptions{
		HTTPClient: client, HTTPHeader: http.Header{"Authorization": {"Bearer " + s.info.Ticket}}, CompressionMode: websocket.CompressionDisabled})
	if err != nil {
		if answer != nil {
			return fmt.Errorf("the gateway answered %d", answer.StatusCode)
		}
		return errors.New("the gateway doesn't answer")
	}
	socket.SetReadLimit(shellFrameMost)
	s.mu.Lock()
	s.socket, s.typed = socket, time.Now()
	s.mu.Unlock()
	// The order is long with many secrets, so it goes in parts; an empty one ends it.
	for len(open) > 0 {
		part := open[:min(len(open), shellFrameMost)]
		if err := s.channel.send(shellFrame{frameOpen, s.number, part}); err != nil {
			return errors.New("the sandbox takes no session")
		}
		open = open[len(part):]
	}
	if err := s.channel.send(shellFrame{frameOpen, s.number, nil}); err != nil {
		return errors.New("the sandbox takes no session")
	}
	return nil
}

// watch keeps the limits that don't depend on the sandbox.
func (s *shellSession) watch() {
	limit := time.NewTimer(time.Duration(s.info.EndsIn) * time.Second)
	defer limit.Stop()
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-s.over:
			return
		case <-limit.C:
			s.end(shellTime)
		case <-ticker.C:
			s.mu.Lock()
			silent := time.Since(s.typed)
			s.mu.Unlock()
			// The bytes are encrypted, so only the helper knows what was typed and ends an idle session on time. When
			// not a byte came for as long, nothing was typed either, whatever the helper says.
			if idle := time.Duration(s.info.IdleSeconds) * time.Second; idle > 0 && silent > idle+10*time.Second {
				s.end(shellIdle)
			}
			if s.host.silentFor() > shellSilence {
				s.end(shellNoContact)
			}
		}
	}
}

// pass counts bytes and waits as long as the rate asks. It says if the session goes on.
func (s *shellSession) pass(n int, count *int64) bool {
	s.mu.Lock()
	*count += int64(n)
	total := s.in + s.out
	now := time.Now()
	if s.nextFree.Before(now) {
		s.nextFree = now
	}
	wait := s.nextFree.Sub(now)
	s.nextFree = s.nextFree.Add(time.Duration(n) * time.Second / shellRate)
	s.mu.Unlock()
	if s.info.MaxBytes > 0 && total > s.info.MaxBytes {
		s.end(shellBytes)
	}
	if wait > 0 {
		select {
		case <-s.over:
		case <-time.After(wait):
		}
	}
	select {
	case <-s.over:
		return false
	default:
		return true
	}
}

func (s *shellSession) fromMember(ctx context.Context) {
	for {
		kind, data, err := s.socket.Read(ctx)
		if err != nil {
			if websocket.CloseStatus(err) == websocket.StatusNormalClosure {
				s.end(shellLogout)
			}
			s.end(shellLost)
			return
		}
		s.mu.Lock()
		s.typed = time.Now()
		s.mu.Unlock()
		if kind != websocket.MessageBinary || !s.pass(len(data), &s.in) || s.channel.send(shellFrame{frameData, s.number, data}) != nil {
			s.end(shellFailed)
			return
		}
	}
}

// toMember is called by the channel's only reader, so the sandbox can't send faster than the member takes it.
func (s *shellSession) toMember(data []byte) {
	s.mu.Lock()
	socket := s.socket
	s.mu.Unlock()
	if socket == nil || !s.pass(len(data), &s.out) {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), shellWriteMost)
	defer cancel()
	if err := socket.Write(ctx, websocket.MessageBinary, data); err != nil {
		s.end(shellLost)
	}
}

// ShellEnded tells Krater how a session ended.
func (a *API) ShellEnded(ctx context.Context, id, reason string, in, out int64) error {
	return a.post(ctx, "/shell/ended", map[string]any{"session": id, "reason": reason, "bytes_in": in, "bytes_out": out}, nil)
}
