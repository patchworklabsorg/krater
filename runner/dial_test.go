package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func quickDials(t *testing.T) {
	try, full, start, first := dialTry, dialFull, startTry, retryFirstWait
	dialTry, dialFull, startTry, retryFirstWait = 30*time.Millisecond, 400*time.Millisecond, 100*time.Millisecond, 5*time.Millisecond
	t.Cleanup(func() { dialTry, dialFull, startTry, retryFirstWait = try, full, start, first })
}

func TestAnAttemptWithoutAnAnswerIsMadeAnew(t *testing.T) {
	quickDials(t)
	calls := 0
	lost := func(until int) dialFunc {
		calls = 0
		return func(ctx context.Context, network, address string) (net.Conn, error) {
			if calls++; calls < until {
				<-ctx.Done() // as a packet that nobody answers
				return nil, &net.OpError{Op: "dial", Net: network, Err: ctx.Err()}
			}
			a, _ := net.Pipe()
			return a, nil
		}
	}
	if conn, err := dialAgain(lost(4))(context.Background(), "tcp", "krater.test:443"); err != nil || conn == nil || calls != 4 {
		t.Fatalf("%v after %d attempts", err, calls)
	}
	began := time.Now()
	if _, err := dialAgain(lost(1000))(context.Background(), "tcp", "krater.test:443"); err == nil {
		t.Fatal("connected")
	} else if took := time.Since(began); took < dialFull || took > 5*dialFull {
		t.Errorf("gave up after %s", took)
	}
	refused := func(context.Context, string, string) (net.Conn, error) {
		calls++
		return nil, &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}
	}
	calls = 0
	if _, err := dialAgain(refused)(context.Background(), "tcp", "krater.test:443"); !errors.Is(err, syscall.ECONNREFUSED) || calls != 1 {
		t.Errorf("a refusal: %v after %d attempts", err, calls)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	began = time.Now()
	if _, err := dialAgain(lost(1000))(ctx, "tcp", "krater.test:443"); err == nil || time.Since(began) > dialFull/2 {
		t.Errorf("went on after its request ended: %v in %s", err, time.Since(began))
	}
}

func TestFailedHowNamesNoAddress(t *testing.T) {
	for want, err := range map[string]error{
		"":            nil,
		"name lookup": fmt.Errorf("x: %w", &net.OpError{Op: "dial", Err: &net.DNSError{Err: "i/o timeout", Name: "krater.test", Server: "10.0.0.2:53", IsTimeout: true}}),
		"connect":     &net.OpError{Op: "dial", Addr: &net.TCPAddr{IP: net.IPv4(10, 0, 0, 7)}, Err: context.DeadlineExceeded},
		"refused":     &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED},
		"no answer":   fmt.Errorf("Post: %w", context.DeadlineExceeded),
		"answer 502":  fmt.Errorf("x: %w", &answerError{502, "krater answered 502"}),
		"other":       errors.New("10.0.0.7 is odd"),
	} {
		if got := failedHow(err); got != want {
			t.Errorf("%v: %q, not %q", err, got, want)
		}
	}
}

// The first tries get no answer. The one that does tells Krater how long it took, and why.
func TestAStartThatGetsNoAnswerIsTriedAgainSoon(t *testing.T) {
	quickDials(t)
	var tries atomic.Int32
	said := make(chan Preparing, 1)
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var before Preparing
		if !strings.HasSuffix(r.URL.Path, "/start") {
			w.WriteHeader(http.StatusForbidden)
			fmt.Fprint(w, `{"error": "over"}`)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&before)
		if tries.Add(1) < 4 {
			<-r.Context().Done()
			return
		}
		select {
		case said <- before:
		default:
		}
		w.WriteHeader(http.StatusForbidden) // enough: the job needn't run
		fmt.Fprint(w, `{"error": "over"}`)
	}))
	defer server.Close()
	began := time.Now()
	dir := t.TempDir()
	_, err := Run(context.Background(), Config{RunnerURL: server.URL, Token: "t", CheckpointDir: dir, OutputDir: dir},
		apiClient(), storageClient(), nil)
	var denied *ErrDenied
	if !errors.As(err, &denied) {
		t.Fatalf("ended with %v", err)
	}
	if got := <-said; got.Tries != 3 || got.Failed != "no answer" || got.SetupSeconds < 0 {
		t.Errorf("Krater heard %+v", got)
	}
	if took := time.Since(began); took > 10*time.Second {
		t.Errorf("took %s", took)
	}
}
