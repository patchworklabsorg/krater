package main

import (
	"context"
	"net"
)

// peerNetwork is how the runners of a cluster's machines talk to each other: over krater1, in the job's own network, by
// a port that the job itself can't reach (docs/compute/clusters.md "The runners' port").
type peerNetwork interface {
	net.Listener
	Dial(ctx context.Context, machine int) (net.Conn, error)
}

const (
	runnerPort = 21100
	// On the runner's sockets and on nothing else: only a program with rights over the job's network can set it.
	runnerMark = 0x6b72
	// How many connections to other runners can be open at once.
	runnerSockets = 8
)
