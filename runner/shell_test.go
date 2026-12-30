package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"
	"golang.org/x/crypto/ssh"
)

// shellVisit is the runner's connection as the gateway sees it.
type shellVisit struct {
	ticket string
	conn   net.Conn
	socket *websocket.Conn
}

func (f *fakeKrater) gateway(w http.ResponseWriter, r *http.Request) {
	socket, err := websocket.Accept(w, r, nil)
	if err != nil {
		return
	}
	socket.SetReadLimit(1 << 20)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f.shellIn <- shellVisit{strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "), websocket.NetConn(ctx, socket, websocket.MessageBinary), socket}
	<-r.Context().Done()
}

func memberKey(t *testing.T) (ssh.Signer, string) {
	t.Helper()
	_, private, err := ed25519.GenerateKey(rand.Reader)
	must(t, err)
	signer, err := ssh.NewSignerFromSigner(private)
	must(t, err)
	return signer, strings.TrimSpace(string(ssh.MarshalAuthorizedKey(signer.PublicKey())))
}

// allow lets a session begin at the next heartbeat.
func (f *fakeKrater) allow(id, key string, more map[string]any) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.session = map[string]any{"id": id, "ticket": "ticket-" + id, "keys": []string{key}, "ends_in": 60, "idle_seconds": 60, "max_bytes": 100 << 20}
	for k, v := range more {
		f.session[k] = v
	}
}

func (f *fakeKrater) visit(t *testing.T) shellVisit {
	t.Helper()
	select {
	case v := <-f.shellIn:
		return v
	case <-time.After(20 * time.Second):
		t.Fatal("the runner didn't come to the gateway")
		return shellVisit{}
	}
}

// ended waits for the report of a session.
func (f *fakeKrater) ended(t *testing.T, id string) map[string]any {
	t.Helper()
	for end := time.Now().Add(20 * time.Second); time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
		f.mu.Lock()
		i := slices.IndexFunc(f.shellEnds, func(e map[string]any) bool { return e["session"] == id })
		if i >= 0 {
			defer f.mu.Unlock()
			return f.shellEnds[i]
		}
		f.mu.Unlock()
	}
	t.Fatalf("Krater didn't hear that session %s ended", id)
	return nil
}

func TestShellFramesComeBackAndNonsenseIsRefused(t *testing.T) {
	var wire bytes.Buffer
	big := bytes.Repeat([]byte{7}, shellFrameMost)
	for _, f := range []shellFrame{{frameHello, 0, nil}, {frameData, 9, big}, {frameClose, 1 << 31, []byte("idle")}} {
		must(t, writeFrame(&wire, f))
		got, err := readFrame(&wire)
		if err != nil || got.kind != f.kind || got.session != f.session || !bytes.Equal(got.data, f.data) {
			t.Errorf("%c came back as %c %d (%d bytes), %v", f.kind, got.kind, got.session, len(got.data), err)
		}
	}
	if err := writeFrame(&wire, shellFrame{frameData, 1, append(big, 0)}); err == nil || wire.Len() > 0 {
		t.Error("a frame that is too long was sent")
	}
	for _, bad := range []string{"d\x00\x00\x00\x01\xff\xff", "X\x00\x00\x00\x01\x00\x00", "\x00\x00\x00\x00\x01\x00\x00"} {
		if _, err := readFrame(strings.NewReader(bad)); !errors.Is(err, errFrame) {
			t.Errorf("%q: %v", bad, err)
		}
	}
}

func FuzzShellFrames(f *testing.F) {
	f.Add([]byte("h\x00\x00\x00\x00\x00\x00d\x00\x00\x00\x01\x00\x02hi"))
	f.Add([]byte("c\x00\x00\x00\x01\x80\x01"))
	f.Fuzz(func(t *testing.T, data []byte) {
		r := bytes.NewReader(data)
		for {
			frame, err := readFrame(r)
			if err != nil {
				return
			}
			if len(frame.data) > shellFrameMost {
				t.Fatal("too long")
			}
			var again bytes.Buffer
			if writeFrame(&again, frame) != nil || !bytes.HasSuffix(data[:len(data)-r.Len()], again.Bytes()) {
				t.Fatal("not the same frame")
			}
		}
	})
}

// hostShell is the host's side with a pipe in the place of the sandbox.
func hostShell(t *testing.T) (*fakeKrater, *shellHost, net.Conn, func()) {
	t.Helper()
	f := newFakeKrater(t)
	f.shell, f.shellIn = true, make(chan shellVisit, 5)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: apiClient()}
	h, err := newShellHost(api)
	must(t, err)
	api.Shell = h
	ours, sandbox := net.Pipe()
	h.attach(ours, jobCommand{Env: []string{"A=b"}})
	t.Cleanup(func() { h.detach(); h.wait(10 * time.Second) })
	beat := func() {
		t.Helper()
		_, err := api.HeartbeatReply(context.Background(), map[string]any{})
		must(t, err)
	}
	return f, h, sandbox, beat
}

func hello(t *testing.T, h *shellHost, sandbox net.Conn) {
	t.Helper()
	must(t, writeFrame(sandbox, shellFrame{kind: frameHello}))
	for end := time.Now().Add(5 * time.Second); h.beat()["ready"] != true; time.Sleep(time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("never ready")
		}
	}
}

// opened reads the frames of an order, and returns its session's number.
func opened(t *testing.T, sandbox net.Conn) (uint32, shellOpen) {
	t.Helper()
	var all []byte
	for {
		f, err := readFrame(sandbox)
		if err != nil || f.kind != frameOpen {
			t.Fatalf("%c, %v", f.kind, err)
		}
		if len(f.data) == 0 {
			var open shellOpen
			must(t, json.Unmarshal(all, &open))
			return f.session, open
		}
		all = append(all, f.data...)
	}
}

func drainFrames(sandbox net.Conn) { go func() { _, _ = io.Copy(io.Discard, sandbox) }() }

func TestShellSessionsBeginOnlyWithKratersWord(t *testing.T) {
	f, h, sandbox, beat := hostShell(t)
	f.allow("one", "ssh-ed25519 AAAA", nil)
	beat()
	if h.session != nil {
		t.Fatal("it began before the helper was there")
	}
	hello(t, h, sandbox)
	beat()
	number, open := opened(t, sandbox)
	if v := f.visit(t); v.ticket != "ticket-one" || open.Job.Env[0] != "A=b" || len(open.HostKey) != ed25519.SeedSize || open.Keys[0] != "ssh-ed25519 AAAA" {
		t.Errorf("ticket %q, order %+v", v.ticket, open)
	}
	first := h.session
	if h.beatEvery(time.Minute) != openBeat || h.beatEvery(10*time.Second) != 10*time.Second {
		t.Error("an open shell doesn't make the heartbeats faster")
	}
	beat()
	if h.session != first {
		t.Error("the same word from Krater began it again")
	}
	// Someone ends it in Krater, and another one begins.
	drainFrames(sandbox)
	f.allow("two", "ssh-ed25519 AAAA", nil)
	beat()
	if got := f.ended(t, "one"); got["reason"] != shellRevoked {
		t.Errorf("one: %v", got)
	}
	f.visit(t)
	if h.session == nil || h.session.number == number {
		t.Error("the second session has no number of its own")
	}
	f.mu.Lock()
	f.session = nil
	f.mu.Unlock()
	beat()
	f.ended(t, "two")
	f.allow("two", "ssh-ed25519 AAAA", nil) // an answer that was on its way
	beat()
	if h.session != nil {
		t.Error("a session that ended began again")
	}
	if h.beatEvery(time.Minute) != time.Minute {
		t.Error("without one they aren't as before")
	}
}

func TestShellLimitsHoldWhateverTheSandboxSays(t *testing.T) {
	old := shellSilence
	defer func() { shellSilence = old }()
	for name, c := range map[string]struct {
		session map[string]any
		silence time.Duration
		member  func(net.Conn)
		want    string
	}{
		"time":       {map[string]any{"ends_in": 1}, old, nil, shellTime},
		"no contact": {nil, 100 * time.Millisecond, nil, shellNoContact},
		"bytes": {map[string]any{"max_bytes": 1000}, old, func(c net.Conn) {
			for range 3 {
				_, _ = c.Write(make([]byte, 500))
			}
		}, shellBytes},
		"the member leaves":    {nil, old, func(c net.Conn) { c.Close() }, shellLogout},
		"too long for a frame": {nil, old, func(c net.Conn) { _, _ = c.Write(make([]byte, shellFrameMost+1)) }, shellLost},
	} {
		t.Run(name, func(t *testing.T) {
			f, h, sandbox, beat := hostShell(t)
			hello(t, h, sandbox)
			shellSilence = c.silence
			defer func() { shellSilence = old }()
			f.allow("s", "ssh-ed25519 AAAA", c.session)
			beat()
			opened(t, sandbox)
			drainFrames(sandbox)
			v := f.visit(t)
			if c.member != nil {
				c.member(v.conn)
			}
			if got := f.ended(t, "s"); got["reason"] != c.want {
				t.Errorf("it ended with %v, want %s", got, c.want)
			}
		})
	}
}

// A job can say anything on the channel. It ends its own shell with it and nothing else.
func TestShellAHostileSandboxOnlyLosesItsShell(t *testing.T) {
	frame := func(f shellFrame) []byte {
		var b bytes.Buffer
		_ = writeFrame(&b, f)
		return b.Bytes()
	}
	for name, says := range map[string][]byte{
		"no hello first":  frame(shellFrame{frameData, 1, []byte("x")}),
		"hello twice":     append(frame(shellFrame{kind: frameHello}), frame(shellFrame{kind: frameHello})...),
		"an order":        append(frame(shellFrame{kind: frameHello}), frame(shellFrame{frameOpen, 1, []byte("{}")})...),
		"nonsense":        bytes.Repeat([]byte{0xff}, 100),
		"endless strays":  append(frame(shellFrame{kind: frameHello}), bytes.Repeat(frame(shellFrame{frameData, 77, make([]byte, 30000)}), 60)...),
		"endless closing": append(frame(shellFrame{kind: frameHello}), bytes.Repeat(frame(shellFrame{frameClose, 77, nil}), 200000)...),
	} {
		_, h, sandbox, _ := hostShell(t)
		_ = sandbox.SetDeadline(time.Now().Add(20 * time.Second))
		_, err := sandbox.Write(says)
		if err == nil {
			_, err = sandbox.Read(make([]byte, 1))
		}
		var late net.Error
		if errors.As(err, &late) && late.Timeout() {
			t.Errorf("%s: the runner still listens", name)
		}
		if h.beat()["ready"] == true {
			t.Errorf("%s: a shell is offered all the same", name)
		}
	}
}

func TestShellTheRateIsKept(t *testing.T) {
	s := &shellSession{over: make(chan struct{})}
	began := time.Now()
	for range 8 {
		s.pass(shellRate/8, &s.out)
	}
	if took := time.Since(began); took < 800*time.Millisecond || took > 3*time.Second {
		t.Errorf("a second's bytes took %s", took)
	}
}

// Without Krater's offer nothing of this is there, and with it a sandbox that can't do it runs the job without.
func TestShellAJobRunsWithoutOneWhereTheSandboxCantHaveIt(t *testing.T) {
	f := newFakeKrater(t)
	f.shell, f.command = true, "echo ran"
	if code, err := runSandboxed(t, f, &plainSandbox{}, nil); code != 0 || err != nil {
		t.Fatalf("%d, %v", code, err)
	}
	if beat := f.heartbeats[0]; beat["shell"] != nil {
		t.Errorf("the heartbeat has %v", beat["shell"])
	}
}
