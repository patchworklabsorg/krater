package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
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
