package main

import (
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"sync"
	"syscall"
	"time"
)

// A machine's network can lose new connections for minutes while open ones go on (a partner site, 2026-12-24: jobs
// started 3 to 6 minutes late). Waiting on one attempt then costs the most: each try here is a new connection, from
// another port, so the first moment that lets one through is enough.
var (
	dialTry  = 5 * time.Second  // for one attempt to connect
	dialFull = 30 * time.Second // for all attempts of one request
)

type dialFunc = func(ctx context.Context, network, address string) (net.Conn, error)

// dialAgain connects with `dial`, which gets dialTry for each attempt, until dialFull is over. Only an attempt that
// got no answer is repeated at once: a refusal or an unknown name is the caller's to try again later.
func dialAgain(dial dialFunc) dialFunc {
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		end := time.Now().Add(dialFull)
		for {
			try, cancel := context.WithTimeout(ctx, dialTry)
			conn, err := dial(try, network, address)
			cancel()
			if err == nil {
				return conn, nil
			}
			var netErr net.Error
			if ctx.Err() != nil || !errors.As(err, &netErr) || !netErr.Timeout() || !time.Now().Before(end) {
				return nil, err
			}
		}
	}
}

// newTransport is Go's default transport, with dialAgain.
func newTransport() *http.Transport {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DialContext = dialAgain((&net.Dialer{KeepAlive: 30 * time.Second}).DialContext)
	return transport
}

// The connection to storage stays open between uploads. Go closes one after 90 idle seconds, and a job's log goes up each
// minute only if it changed, checkpoints every 10: so nearly every upload after a quiet minute needed a new connection,
// just what a site's network can lose for minutes (production, 2026-12-27: up to 17). Cloudflare, in front of storage,
// closes a silent one after 6 to 7 minutes, and one with these pings not within 14 (measured the same day). They also
// keep it alive in the site's router, and find a dead one.
var (
	storageIdle = 12 * time.Minute
	storagePing = 30 * time.Second
)

// storageTransport is newTransport for storage: it connects with `dial` over a line, and keeps as many idle connections
// as files go up or down at once (the default keeps 2, so most transfers would open a new TLS connection).
func storageTransport(dial dialFunc) *http.Transport {
	transport := newTransport()
	transport.DialContext = (&line{to: "Krater's storage"}).dialer(dial)
	transport.MaxIdleConnsPerHost = transferWorkers
	transport.IdleConnTimeout = storageIdle
	// The answer to a ping may take long: on a slow line it waits behind the bytes of an upload.
	transport.HTTP2 = &http.HTTP2Config{SendPingTimeout: storagePing, PingTimeout: time.Minute}
	return transport
}

// jobStorageClient is a job's HTTP client for presigned storage URLs.
func jobStorageClient() *http.Client {
	return &http.Client{Transport: storageTransport((&net.Dialer{KeepAlive: 30 * time.Second}).DialContext)}
}

var (
	// dialPause is the longest pause after an attempt that nobody answered. Its length is random: a site's machines
	// lose their connections together, and mustn't all ask at the same moment.
	dialPause = 2 * time.Second
	// tellEvery is how often the log says that a line is still down.
	tellEvery = 10 * time.Minute
)

// line is the way to one host. While nobody answers there, one attempt at a time asks for all that wait, and the log
// gets a line when that begins and one when it is over, instead of some for each file.
type line struct {
	to   string // for the log: never an address
	mu   sync.Mutex
	down time.Time // since when nobody answers; zero while somebody does
	// Attempts since then, and when the log last said so.
	tries int
	told  time.Time
	turn  chan struct{}
}

// noConnection is an attempt to connect that failed, without the address that Go's error names.
type noConnection struct {
	to    string
	took  time.Duration
	tries int
	err   error
}

func (e *noConnection) Error() string {
	how := failedHow(e.err)
	if how == "connect" {
		how = "no answer"
	}
	return fmt.Sprintf("no connection to %s for %s (%s, %d attempts)", e.to, e.took.Round(time.Second), how, e.tries)
}

func (e *noConnection) Unwrap() error { return e.err }

// dialer is dialAgain over this line.
func (l *line) dialer(dial dialFunc) dialFunc {
	l.turn = make(chan struct{}, 1)
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		full, stop := context.WithTimeout(ctx, dialFull)
		defer stop()
		var last error
		for {
			mine := false
			if l.isDown() {
				select {
				case l.turn <- struct{}{}:
					if mine = l.isDown(); !mine {
						<-l.turn // it is over: no need to go one by one
					}
				case <-full.Done():
					return nil, l.failed(ctx, last)
				}
			}
			began := time.Now()
			try, cancel := context.WithTimeout(ctx, dialTry)
			conn, err := dial(try, network, address)
			cancel()
			var netErr net.Error
			lost := err != nil && ctx.Err() == nil && errors.As(err, &netErr) && netErr.Timeout()
			if err == nil {
				l.up()
			} else if lost {
				l.lost(began)
			}
			if mine {
				if lost {
					select {
					case <-time.After(rand.N(dialPause)):
					case <-ctx.Done():
					}
				}
				<-l.turn
			}
			switch last = err; {
			case err == nil:
				return conn, nil
			case ctx.Err() != nil:
				return nil, err
			case !lost: // a refusal or an unknown name: the caller's to try again later
				return nil, &noConnection{l.to, time.Since(began), 1, err}
			case full.Err() != nil:
				return nil, l.failed(ctx, err)
			}
		}
	}
}

func (l *line) isDown() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return !l.down.IsZero()
}

func (l *line) up() {
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.told.IsZero() {
		logf("%s can be reached again after %s (%d attempts to connect got no answer)", l.to,
			time.Since(l.down).Round(time.Second), l.tries)
	}
	l.down, l.told, l.tries = time.Time{}, time.Time{}, 0
}

func (l *line) lost(began time.Time) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.down.IsZero() {
		l.down = began
	}
	l.tries++
	if took := time.Since(l.down); took >= dialFull-dialTry && (l.told.IsZero() || time.Since(l.told) >= tellEvery) {
		l.told = time.Now()
		logf("no connection to %s for %s (no answer, %d attempts); trying on. Files that can't go up now go up later", l.to,
			took.Round(time.Second), l.tries)
	}
}

// failed is the error for a request that waited dialFull; `err` is what its own last attempt got, if it had a turn.
func (l *line) failed(ctx context.Context, err error) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if err == nil {
		err = &net.OpError{Op: "dial", Err: context.DeadlineExceeded}
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	took := dialFull
	if !l.down.IsZero() {
		took = time.Since(l.down)
	}
	return &noConnection{l.to, took, max(l.tries, 1), err}
}

// passing says that a later try may go better: nobody answered, or the answer was that it is too much or broken now.
func passing(err error) bool {
	var answered *answerError
	if errors.As(err, &answered) {
		return answered.status == http.StatusTooManyRequests || answered.status >= 500
	}
	return errors.As(err, new(*noConnection)) || errors.As(err, new(*unanswered)) || errors.As(err, new(*url.Error)) ||
		errors.Is(err, errStalled)
}

// apiClient is the HTTP client for Krater's own API.
func apiClient() *http.Client {
	return &http.Client{Timeout: 60 * time.Second, Transport: newTransport()}
}

// failedHow names the kind of an error for Krater. Never its text: that can name addresses of the site.
func failedHow(err error) string {
	var dns *net.DNSError
	var op *net.OpError
	var netErr net.Error
	var answered *answerError
	switch {
	case err == nil:
		return ""
	case errors.As(err, &answered):
		return fmt.Sprintf("answer %d", answered.status)
	case errors.As(err, &dns):
		return "name lookup"
	case errors.Is(err, syscall.ECONNREFUSED):
		return "refused"
	case errors.As(err, &op) && op.Op == "dial":
		return "connect"
	case errors.As(err, &netErr) && netErr.Timeout(), errors.Is(err, context.DeadlineExceeded):
		return "no answer"
	}
	return "other"
}
