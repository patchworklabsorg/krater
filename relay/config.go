package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/netip"
	"os"
	"regexp"
	"slices"
	"strings"
)

// Config is the relay's one file. It holds nothing of Krater's: no token, no account, no address of a site unless the
// site's public address is listed in `blocked`.
type Config struct {
	ListenPort     int      `json:"listen_port"`
	PrivateKeyFile string   `json:"private_key_file"`
	Uplink         string   `json:"uplink"`           // the host's interface to the internet
	HostAddresses  []string `json:"host_addresses"`   // the host's public addresses, as the internet sees them
	Outgoing       string   `json:"outgoing_address"` // an address of the host's for jobs alone; blank: the host's own
	Blocked        []string `json:"blocked"`          // networks no job may reach, besides those in alwaysBlocked
	BlockedFile    string   `json:"blocked_file"`     // more of them, one in a line, in a file that others can't read
	IPTables       bool     `json:"iptables"`         // the host has iptables rules that drop what it forwards, as Docker does
	Peers          []Peer   `json:"peers"`
	PerMachine     int      `json:"slots_per_machine"` // at most; blank: all of them
	Limits         Limits   `json:"limits"`
	Total          Total    `json:"total"`
	Cut            Cut      `json:"cut"`
	LogDays        int      `json:"log_days"`
}

// Peer is one job slot of one machine: a GPU has one key, used by one job at a time.
type Peer struct {
	Name      string `json:"name"` // shows in the log: name no site and no machine
	PublicKey string `json:"public_key"`
	Address   string `json:"address"` // the job's own, inside the tunnel
}

// Limits hold for each peer, so that one job can't use up the relay.
type Limits struct {
	MBytesPerSecond         int `json:"mbytes_per_second"`  // each way
	PacketsPerSecond        int `json:"packets_per_second"` // each way: small packets cost the host as much as large ones
	NewConnectionsPerSecond int `json:"new_connections_per_second"`
	Connections             int `json:"connections"`      // open at once
	GBytesPerMonth          int `json:"gbytes_per_month"` // both ways
	LogMBytes               int `json:"log_mbytes"`       // of the connection log, all days together
}

// Total holds for all peers together, so that the relay can't use up its host. A peer that uses more than its own share
// of the month or the log is cut off. When all together do, or the disk is almost full, the relay stops.
type Total struct {
	Limits
	MinFreeMBytes int `json:"min_free_mbytes"` // on the log's disk
}

// Cut says what one peer does in a minute before the relay cuts it off, until a person lets it back.
type Cut struct {
	Refused      int `json:"refused_per_minute"`
	Destinations int `json:"destinations_per_minute"` // different addresses: more looks like a scan
	DayTotal     int `json:"destinations_per_day"`    // the same for a slow one
}

const (
	link   = "krater-relay" // WireGuard, in the relay's own network namespace
	inside = "out0"         // that namespace's way out
	hostUp = "krater-up"    // its other end, on the host
	// The two ends' addresses. Link-local, so they can't be in use for anything that is routed.
	insideAddress, hostAddress = "169.254.198.2", "169.254.198.1"
	// The relay's own address in the tunnel, and the port where a job that starts asks for a clean slot (hello.go).
	jobSide   = "198.18.0.1"
	helloPort = 51821
	signPort  = 51822 // on the host's end of the link: see hostHolds
	// The jobs' connections leave from these ports, on the host too, so that the log has the port that the world saw. Each
	// slot has an equal part of them, so that the host can tell slots apart. They are outside the range that Linux gives to
	// a host's own connections.
	firstPort, allPorts = 16384, 16384
	maxPeers            = 64
	// A connection that is silent for this long is forgotten. The kernel's own default is five days.
	idleSeconds = 600
	// MTU leaves room for WireGuard inside Tailscale (1280). The machines' side has the same number.
	mtu = 1200
)

// alwaysBlocked is all that isn't the public internet: private and link-local ranges with the clouds' metadata
// addresses, the tailnet's range, and the reserved ones. IPv6 isn't forwarded at all.
var alwaysBlocked = []string{
	"0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "168.63.129.16/32", "169.254.0.0/16", "172.16.0.0/12",
	"192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24",
	"203.0.113.0/24", "224.0.0.0/3",
}

// jobRange is where the jobs' own addresses are: a range for benchmarks, which no real network and no tailnet uses.
var jobRange = netip.MustParsePrefix("198.18.0.0/15")

// clusterRange is a part of it that the machines of a cluster use to reach each other (runner/cluster.go).
var clusterRange = netip.MustParsePrefix("198.19.0.0/24")

var (
	interfaceName = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}$`)
	peerName      = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,39}$`)
)

func readConfig(path string) (*Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	c := &Config{Limits: Limits{MBytesPerSecond: 25, PacketsPerSecond: 25_000, NewConnectionsPerSecond: 20, Connections: 1024},
		Total: Total{Limits: Limits{MBytesPerSecond: 50, PacketsPerSecond: 50_000, NewConnectionsPerSecond: 100, Connections: 8192,
			LogMBytes: 4000}, MinFreeMBytes: 2000},
		Cut: Cut{Refused: 600, Destinations: 1000, DayTotal: 5000}, LogDays: 30}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(c); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	if n := len(c.Peers); n > 0 { // each slot's share
		if c.Limits.GBytesPerMonth == 0 {
			c.Limits.GBytesPerMonth = max(c.Total.GBytesPerMonth/n, 1)
		}
		if c.Limits.LogMBytes == 0 {
			c.Limits.LogMBytes = max(c.Total.LogMBytes/n, 1)
		}
	}
	if c.PerMachine == 0 {
		c.PerMachine = len(c.Peers)
	}
	// These networks can be a site's own, which nobody else should learn from the relay.
	if len(c.Blocked) > 0 && othersRead(path) {
		return nil, fmt.Errorf("%s has `blocked`, and others can read it: use blocked_file, or chmod 640", path)
	}
	if c.BlockedFile != "" {
		if othersRead(c.BlockedFile) {
			return nil, errors.New("others can read blocked_file: chmod 640 it")
		}
		data, err := os.ReadFile(c.BlockedFile)
		if err != nil {
			return nil, err
		}
		c.Blocked = append(c.Blocked, strings.Fields(string(data))...)
	}
	return c, c.check()
}

func othersRead(path string) bool {
	info, err := os.Stat(path)
	return err != nil || info.Mode().Perm()&0o007 != 0
}

func (c *Config) check() error {
	var wrong []error
	bad := func(format string, args ...any) { wrong = append(wrong, fmt.Errorf(format, args...)) }
	if c.ListenPort < 1024 || c.ListenPort > 65535 {
		bad("listen_port must be 1024 to 65535")
	}
	if !interfaceName.MatchString(c.Uplink) || c.Uplink == hostUp || c.Uplink == "lo" {
		bad("uplink must be the interface to the internet")
	}
	if c.PrivateKeyFile == "" {
		bad("private_key_file is missing")
	}
	if a, err := netip.ParseAddr(c.Outgoing); c.Outgoing != "" && (err != nil || !a.Is4()) {
		bad("outgoing_address must be an IPv4 address of this host")
	}
	// A provider often translates the public address, so the host itself doesn't know it, and a job's connection to it
	// would leave by the uplink and come back to the host's services as a visitor.
	if len(c.HostAddresses) == 0 {
		bad("host_addresses is missing: the host's public addresses, which jobs may not reach")
	}
	for _, s := range c.HostAddresses {
		if a, err := netip.ParseAddr(s); err != nil || !a.Is4() {
			bad("host_addresses: %q isn't an IPv4 address", s)
		}
	}
	for name, l := range map[string]Limits{"limits": c.Limits, "total": c.Total.Limits} {
		if l.MBytesPerSecond < 1 || l.PacketsPerSecond < 1 || l.NewConnectionsPerSecond < 1 || l.Connections < 1 || l.LogMBytes < 1 {
			bad("%s must be 1 or more", name)
		}
	}
	// Or else a few slots with all they may have open would leave nothing for the others.
	if n := c.Limits.Connections * len(c.Peers); c.Total.Connections < n {
		bad("total.connections must be at least limits.connections for each peer: %d", n)
	}
	if c.PerMachine < 1 || c.PerMachine > max(len(c.Peers), 1) {
		bad("slots_per_machine must be 1 to the number of peers")
	}
	if c.Total.GBytesPerMonth < 1 {
		bad("total.gbytes_per_month is missing")
	} else if c.Limits.GBytesPerMonth < 1 {
		bad("limits must be 1 or more")
	}
	if c.LogDays < 1 || c.Total.MinFreeMBytes < 1 || c.Cut.Refused < 1 || c.Cut.Destinations < 1 || c.Cut.DayTotal < 1 {
		bad("log_days, min_free_mbytes and what is in cut must be 1 or more")
	}
	for _, s := range c.Blocked {
		if p, err := netip.ParsePrefix(s); err != nil || !p.Addr().Is4() || p != p.Masked() || p.Bits() < 2 {
			bad("blocked has something that isn't an IPv4 network like 203.0.113.0/24") // not what: it goes to the journal
		}
	}
	if len(c.Peers) == 0 {
		bad("there are no peers")
	}
	if len(c.Peers) > maxPeers {
		bad("there are more than %d peers", maxPeers)
	}
	seen := map[string]bool{}
	for i, p := range c.Peers {
		if !peerName.MatchString(p.Name) {
			bad("peer %d: a name has lower case letters, digits and dashes, 40 at most", i)
		}
		if key, err := base64.StdEncoding.DecodeString(p.PublicKey); err != nil || len(key) != 32 {
			bad("peer %d: public_key isn't a WireGuard key", i)
		}
		if a, err := netip.ParseAddr(p.Address); err != nil || !jobRange.Contains(a) || a.String() != p.Address || p.Address == jobSide {
			bad("peer %d: address isn't in %s, or is the relay's own", i, jobRange)
		} else if clusterRange.Contains(a) {
			bad("peer %d: address is in %s, which the machines of a cluster use to reach each other", i, clusterRange)
		}
		for _, value := range []string{"name " + p.Name, "key " + p.PublicKey, "address " + p.Address} {
			if seen[value] {
				bad("peer %d: another peer has the same %s", i, strings.Fields(value)[0])
			}
			seen[value] = true
		}
	}
	return errors.Join(wrong...)
}

// blocks says if no job reaches any address of a network: one line of the configuration must hold all of it.
func (c *Config) blocks(network string) bool {
	p, err := netip.ParsePrefix(network)
	return err == nil && slices.ContainsFunc(slices.Concat(alwaysBlocked, c.Blocked), func(s string) bool {
		b, err := netip.ParsePrefix(s)
		return err == nil && b.Bits() <= p.Bits() && b.Contains(p.Addr())
	})
}

// privateKey reads the key, which only the relay's user may be able to.
func (c *Config) privateKey() (string, error) {
	info, err := os.Stat(c.PrivateKeyFile)
	if err != nil {
		return "", err
	}
	if info.Mode().Perm()&0o077 != 0 {
		return "", errors.New("others can read the private key: chmod 600 it")
	}
	data, err := os.ReadFile(c.PrivateKeyFile)
	if err != nil {
		return "", err
	}
	text := strings.TrimSpace(string(data))
	if key, err := base64.StdEncoding.DecodeString(text); err != nil || len(key) != 32 {
		return "", errors.New("private_key_file holds no WireGuard key") // not what it does hold
	}
	return text, nil
}

// portsEach is how many ports a slot has, a power of two: more connections than that to one address and port can't be open.
func (c *Config) portsEach() int {
	each := allPorts
	for each*len(c.Peers) > allPorts {
		each /= 2
	}
	return each
}

// linkPackets is a little more than what one slot's link sends within its limits. On this side of WireGuard each packet
// of the wire counts, and none is put together.
func (c *Config) linkPackets() int {
	return max(c.Limits.PacketsPerSecond, c.Limits.MBytesPerSecond<<20/(mtu-40)) * 5 / 4
}

// wireguard is what `wg setconf` reads. A peer can send from its own address only.
func (c *Config) wireguard(key string) string {
	var b strings.Builder
	fmt.Fprintf(&b, "[Interface]\nPrivateKey = %s\nListenPort = %d\n", key, c.ListenPort)
	for _, p := range c.Peers {
		fmt.Fprintf(&b, "[Peer]\nPublicKey = %s\nAllowedIPs = %s/32\n", p.PublicKey, p.Address)
	}
	return b.String()
}
