package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"
)

// badNetwork loses new connections while `lost`, as a partner site did on 2026-12-27 for 4 to 25 minutes at a time:
// nobody answers them, and connections that are open go on.
type badNetwork struct {
	dial       dialFunc
	lost       atomic.Bool
	attempts   atomic.Int32
	atOnce     atomic.Int32
	mostAtOnce atomic.Int32
}

func (b *badNetwork) DialContext(ctx context.Context, network, address string) (net.Conn, error) {
	b.attempts.Add(1)
	now := b.atOnce.Add(1)
	defer b.atOnce.Add(-1)
	for most := b.mostAtOnce.Load(); now > most && !b.mostAtOnce.CompareAndSwap(most, now); most = b.mostAtOnce.Load() {
	}
	if b.lost.Load() {
		<-ctx.Done()
		return nil, &net.OpError{Op: "dial", Net: network, Addr: &net.TCPAddr{IP: net.IPv4(203, 0, 113, 7), Port: 443},
			Err: os.ErrDeadlineExceeded}
	}
	return b.dial(ctx, network, address)
}

func quickLine(t *testing.T) {
	quickDials(t)
	pause, again, patience, tell := dialPause, syncAgain, finalPushPatience, tellEvery
	dialPause, syncAgain, finalPushPatience, tellEvery = 5*time.Millisecond, 20*time.Millisecond, 20*time.Second, time.Hour
	t.Cleanup(func() { dialPause, syncAgain, finalPushPatience, tellEvery = pause, again, patience, tell })
}

// keepLog collects the log until the test ends.
func keepLog(t *testing.T) func() string {
	var mu sync.Mutex
	var lines bytes.Buffer
	previous := log.Writer()
	log.SetOutput(writerFunc(func(p []byte) (int, error) {
		mu.Lock()
		defer mu.Unlock()
		return lines.Write(p)
	}))
	t.Cleanup(func() { log.SetOutput(previous) })
	return func() string {
		mu.Lock()
		defer mu.Unlock()
		return lines.String()
	}
}

type writerFunc func([]byte) (int, error)

func (f writerFunc) Write(p []byte) (int, error) { return f(p) }

// pipeListener serves connections made in memory, so that the test's clock can run ahead.
type pipeListener struct {
	conns chan net.Conn
	done  chan struct{}
}

func (l *pipeListener) Accept() (net.Conn, error) {
	select {
	case c := <-l.conns:
		return c, nil
	case <-l.done:
		return nil, net.ErrClosed
	}
}
func (l *pipeListener) Close() error   { close(l.done); return nil }
func (l *pipeListener) Addr() net.Addr { return &net.TCPAddr{} }

// A job's log goes up each minute if it changed, and checkpoints every 10. Go drops a connection that was idle for 90
// seconds, so one quiet minute meant a new one, and that is what the site's network lost.
func TestAQuietSpellNeedsNoNewConnectionToStorage(t *testing.T) {
	for _, quiet := range []time.Duration{2 * time.Minute, 10*time.Minute + 30*time.Second} {
		t.Run(quiet.String(), func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				l := &pipeListener{conns: make(chan net.Conn), done: make(chan struct{})}
				server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { io.Copy(io.Discard, r.Body) })}
				go server.Serve(l)
				defer server.Close()
				bad := &badNetwork{dial: func(context.Context, string, string) (net.Conn, error) {
					here, there := net.Pipe()
					l.conns <- there
					return here, nil
				}}
				transport := storageTransport(bad.DialContext)
				defer transport.CloseIdleConnections()
				s := &Syncer{Area: "logs", Storage: &http.Client{Transport: transport}}
				file := filepath.Join(t.TempDir(), "attempt-1.log")
				write(t, file, "a line", 0o644)
				if _, err := s.put(t.Context(), "http://storage.test/x", file, 0, 6); err != nil {
					t.Fatal(err)
				}
				bad.lost.Store(true)
				time.Sleep(quiet)
				if _, err := s.put(t.Context(), "http://storage.test/x", file, 0, 6); err != nil {
					t.Errorf("after %s without an upload: %v", quiet, err)
				}
			})
		})
	}
}

// What keeps the connection open over HTTP/2, also in a router that forgets quiet ones.
func TestAnIdleConnectionToStorageIsPinged(t *testing.T) {
	old := storagePing
	storagePing = 50 * time.Millisecond
	t.Cleanup(func() { storagePing = old })
	server := httptest.NewUnstartedServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	server.EnableHTTP2 = true
	server.StartTLS()
	defer server.Close()
	var sent atomic.Int64
	transport := storageTransport(func(ctx context.Context, network, address string) (net.Conn, error) {
		conn, err := (&net.Dialer{}).DialContext(ctx, network, address)
		return countedConn{conn, &sent}, err
	})
	transport.TLSClientConfig = server.Client().Transport.(*http.Transport).TLSClientConfig
	defer transport.CloseIdleConnections()
	resp, err := (&http.Client{Transport: transport}).Get(server.URL)
	if err != nil || resp.ProtoMajor != 2 {
		t.Fatalf("%v, %v", resp, err)
	}
	resp.Body.Close()
	time.Sleep(30 * time.Millisecond)
	before := sent.Load()
	for end := time.Now().Add(5 * time.Second); sent.Load() == before; time.Sleep(10 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("nothing was sent on the idle connection")
		}
	}
}

type countedConn struct {
	net.Conn
	sent *atomic.Int64
}

func (c countedConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	c.sent.Add(int64(n))
	return n, err
}

// The command ends while no new connection gets through, for longer than the retries of the last upload used to last.
// The job then showed as succeeded, without its last files.
func TestAJobThatEndsWhileStorageCantBeReachedKeepsItsFiles(t *testing.T) {
	quickRetries(t, 100*time.Millisecond)
	quickLine(t)
	said := keepLog(t)
	f := newFakeKrater(t)
	f.command = `echo 0.93 > "$KRATER_OUTPUT_DIR/score.txt"; echo 7 > "$KRATER_CHECKPOINT_DIR/step.txt"`
	bad := &badNetwork{dial: (&net.Dialer{}).DialContext}
	bad.lost.Store(true)
	time.AfterFunc(3*time.Second, func() { bad.lost.Store(false) })

	code, err := Run(context.Background(), f.cfg(t), http.DefaultClient,
		&http.Client{Transport: storageTransport(bad.DialContext)}, noGPU)

	if err != nil || code != 0 {
		t.Fatalf("Run = %d, %v", code, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if string(f.objects["outputs/score.txt"]) != "0.93\n" || string(f.objects["checkpoints/step.txt"]) != "7\n" {
		t.Errorf("stored: %v\n%s", keys(f.objects), said())
	}
	if strings.Contains(said(), "NOT fully saved") {
		t.Errorf("warned although all is stored:\n%s", said())
	}
}

// A refusal doesn't go away: a rented machine mustn't bill for it as long.
func TestAnAnswerThatWontChangeIsntWaitedForLonger(t *testing.T) {
	quickRetries(t, 50*time.Millisecond)
	quickLine(t)
	for _, c := range []struct {
		err    error
		longer bool
	}{
		{&answerError{403, "storage answered 403"}, false},
		{fmt.Errorf("%w%s", errStorageFull, "the project's storage is full"), false},
		{&answerError{503, "storage answered 503"}, true},
		{&answerError{429, "storage answered 429"}, true},
		{fmt.Errorf("uploading: %w", &noConnection{to: "storage"}), true},
		{fmt.Errorf("no progress: %w", errStalled), true},
	} {
		if got := passing(c.err); got != c.longer {
			t.Errorf("%v: %v", c.err, got)
		}
	}
	began := time.Now()
	err := retryFinal(context.Background(), time.Now(), func() error { return &answerError{403, "storage answered 403"} })
	if err == nil || time.Since(began) > 5*time.Second {
		t.Errorf("%v after %s", err, time.Since(began))
	}
}

// Before, the next try came with the next interval, 10 minutes later.
func TestCheckpointsThatFoundNoConnectionGoUpSoonAfterIt(t *testing.T) {
	quickLine(t)
	said := keepLog(t)
	f := newFakeKrater(t)
	bad := &badNetwork{dial: (&net.Dialer{}).DialContext}
	bad.lost.Store(true)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "a", 0o644)
	write(t, filepath.Join(dir, "b.txt"), "b", 0o644)
	write(t, filepath.Join(dir, "c.txt"), "c", 0o644)
	cfg := f.cfg(t)
	s := NewSyncer(&API{BaseURL: cfg.RunnerURL, Token: cfg.Token, HTTP: http.DefaultClient}, "checkpoints", dir,
		&http.Client{Transport: storageTransport(bad.DialContext)})
	ctx, cancel := context.WithCancel(context.Background())
	over := make(chan struct{})
	go func() { defer close(over); syncLoop(ctx, s, 4*time.Second) }()
	defer func() { cancel(); <-over }()

	// The first push begins after 4 s and gives up after 4 tries of 0.4 s each; the next interval would be at 8 s.
	time.Sleep(6 * time.Second)
	bad.lost.Store(false)
	back := time.Now()
	for {
		f.mu.Lock()
		n := len(f.objects)
		f.mu.Unlock()
		if n == 3 {
			break
		}
		if time.Since(back) > 1500*time.Millisecond {
			t.Fatalf("%d of 3 files are stored\n%s", n, said())
		}
		time.Sleep(10 * time.Millisecond)
	}
	text := said()
	if n := strings.Count(text, "\n"); n > 8 {
		t.Errorf("%d lines for one outage:\n%s", n, text)
	}
	for _, want := range []string{"no connection to Krater's storage for ", "attempts", "reached again after "} {
		if !strings.Contains(text, want) {
			t.Errorf("no %q in:\n%s", want, text)
		}
	}
	if strings.Contains(text, "203.0.113") || strings.Contains(text, "127.0.0.1") {
		t.Errorf("an address in:\n%s", text)
	}
}

// Many uploads wait for storage; only one of them asks at a time, once it is known that nobody answers.
func TestOneAttemptAtATimeWhileNobodyAnswers(t *testing.T) {
	quickLine(t)
	keepLog(t)
	bad := &badNetwork{dial: func(context.Context, string, string) (net.Conn, error) {
		here, _ := net.Pipe()
		return here, nil
	}}
	bad.lost.Store(true)
	dial := (&line{to: "Krater's storage"}).dialer(bad.DialContext)
	if _, err := dial(context.Background(), "tcp", "storage.test:443"); err == nil {
		t.Fatal("connected")
	}
	bad.mostAtOnce.Store(0)
	var wg sync.WaitGroup
	for range 10 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			_, err := dial(context.Background(), "tcp", "storage.test:443")
			var none *noConnection
			if !errors.As(err, &none) || none.tries < 2 || failedHow(err) != "connect" {
				t.Errorf("%v", err)
			}
		}()
	}
	wg.Wait()
	if most := bad.mostAtOnce.Load(); most != 1 {
		t.Errorf("%d attempts at once", most)
	}
	// Once one gets through, the others don't wait for each other.
	bad.lost.Store(false)
	began := time.Now()
	for range 10 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := dial(context.Background(), "tcp", "storage.test:443"); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	if took := time.Since(began); took > dialFull {
		t.Errorf("took %s", took)
	}
	ctx, cancel := context.WithCancel(context.Background())
	bad.lost.Store(true)
	time.AfterFunc(20*time.Millisecond, cancel)
	if _, err := dial(ctx, "tcp", "storage.test:443"); err == nil || errors.As(err, new(*noConnection)) {
		t.Errorf("cancelled: %v", err)
	}
}

// One file is refused for good and another finds no connection: the push is worth another try soon.
func TestAPushThatFailedInBothWaysIsTriedAgainSoon(t *testing.T) {
	quickLine(t)
	keepLog(t)
	f := newFakeKrater(t)
	f.refuse = "a.txt"
	bad := &badNetwork{}
	bad.lost.Store(true)
	dir := t.TempDir()
	write(t, filepath.Join(dir, "a.txt"), "a", 0o644)
	write(t, filepath.Join(dir, "b.txt"), "b", 0o644)
	cfg := f.cfg(t)
	s := NewSyncer(&API{BaseURL: cfg.RunnerURL, Token: cfg.Token, HTTP: http.DefaultClient}, "checkpoints", dir,
		&http.Client{Transport: storageTransport(bad.DialContext)})
	if _, err := s.Push(context.Background()); !errors.As(err, new(*noConnection)) {
		t.Errorf("%v", err)
	}
}
