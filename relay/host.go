package main

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"slices"
	"strings"
	"syscall"
	"time"
)

// The service has no right on the host, so it can't end a slot's connections in the host's table, and entries that stay
// there count against the slot's next job. This program can, in a service of its own (krater-relay-host.service), and it
// does nothing else: it reads the name of a slot from a socket that only the relay's group can open, ends the relay's own
// connections on that slot's ports, and says ok.

const hostSaysOK = "ok\n"

func (c *Config) host() error {
	if err := os.Remove(*hostSocket); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	old := syscall.Umask(0o117) // 0660
	l, err := net.Listen("unix", *hostSocket)
	syscall.Umask(old)
	if err != nil {
		return err
	}
	if err := ready(); err != nil {
		return err
	}
	return c.serveHost(l, kernelTable{})
}

func (c *Config) serveHost(l net.Listener, t table) error {
	for {
		conn, err := l.Accept()
		if err != nil {
			return err
		}
		go c.answerRelay(conn, t) // the next slot doesn't wait for this one
	}
}

func (c *Config) answerRelay(conn net.Conn, t table) {
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(hostWait))
	line, _ := bufio.NewReader(io.LimitReader(conn, 100)).ReadString('\n')
	slot := slices.IndexFunc(c.Peers, func(p Peer) bool { return p.Name+"\n" == line })
	if slot < 0 {
		fmt.Fprintln(os.Stderr, "someone asked for a slot that doesn't exist")
	} else if err := forget(t, c.Peers[slot].Name, c.ofSlotOnHost(slot)); err != nil {
		fmt.Fprintln(os.Stderr, c.Peers[slot].Name+":", err)
	} else {
		_, _ = io.WriteString(conn, hostSaysOK)
	}
}

const hostWait = 10 * time.Second

// askHost has the slot's connections ended in the host's table.
func askHost(slot string) error {
	conn, err := net.DialTimeout("unix", *hostSocket, hostWait)
	if err != nil {
		return err
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(hostWait))
	if _, err := io.WriteString(conn, slot+"\n"); err != nil {
		return err
	}
	answer, err := io.ReadAll(io.LimitReader(conn, 100))
	if err != nil || strings.TrimSpace(string(answer)) != strings.TrimSpace(hostSaysOK) {
		return errors.New("krater-relay-host didn't end the slot's connections: see its journal")
	}
	return nil
}
