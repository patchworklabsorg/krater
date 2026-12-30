package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/url"
	"os"
	"slices"
	"strings"
)

// AgentConfig is a site's local configuration (docs/compute/partner.md "The machine agent"). It is all that differs
// between partners: nothing here can weaken the sandbox, only say what the machine offers and what else to block.
type AgentConfig struct {
	KraterURL string `json:"krater_url"`
	// Networks of the site that jobs must not reach and that the machine can't see by itself, first of all the public
	// address that the internet sees. The field must be there, if only as an empty list, so that nobody leaves it out by
	// accident.
	SiteNetworks *[]string `json:"site_networks"`
	Resolvers    []string  `json:"resolvers"` // public DNS servers for jobs; default 1.1.1.1 and 8.8.8.8
	// Jobs reach the internet through this relay and in no other way (relay.md).
	Relay RelayConfig `json:"relay"`
	// An https address that answers with the caller's address. The escape test asks it, to see that the internet sees the
	// relay and not this machine.
	EchoURL string `json:"echo_url"`
	// The keys that Patchwork signs images with. With one or more, no image runs without a signature of one of them
	// (imageverify.go). Empty: signatures aren't checked, and Krater gives this machine no job once it signs its images.
	ImageKeys []imageKey `json:"image_keys"`
	// The GPUs Krater may use, by UUID (nvidia-smi -L); empty: all.
	GPUs []string `json:"gpus"`
	// Left for the machine itself.
	ReserveMemoryGB float64 `json:"reserve_memory_gb"` // default 8
	ReserveCPUs     float64 `json:"reserve_cpus"`      // default 1
	ReserveDiskGB   int64   `json:"reserve_disk_gb"`   // default 20
	ProcessesPerGPU int64   `json:"processes_per_gpu"` // default 4096
	ImageCacheGB    int64   `json:"image_cache_gb"`    // default 100
	// Take the machine back while someone sits at it. A file named "pause" in the agent's folder does that at any time.
	PauseWhenInUse bool `json:"pause_when_in_use"`
	// What each project may keep on this machine between its jobs; 0, the default: nothing. A folder that no job used for
	// so many days goes; default 14.
	SharedGB       int64 `json:"shared_gb"`
	SharedKeepDays int   `json:"shared_keep_days"`
}

// RelayConfig is the relay and this machine's places there: an address for each GPU that Krater may use. The relay's
// operator gives the addresses, and gets the keys that `krater-runner agent --keys` prints.
type RelayConfig struct {
	Endpoint string `json:"endpoint"` // host:port
	// Other servers that are the same relay: with its key, its places and its blocked networks. They are used only when
	// Krater says so (pollAnswer.Relays).
	More      []string `json:"more_endpoints"`
	PublicKey string   `json:"public_key"`
	Addresses []string `json:"addresses"`
}

const maxRelays = 4

// order makes a list of server numbers out of what Krater said: 0 is Endpoint, and the others are those in More. Without
// one that this machine has, it is server 0 alone.
func (r RelayConfig) order(numbers []int) []int {
	var got []int
	for _, n := range numbers {
		if n >= 0 && n <= len(r.More) && !slices.Contains(got, n) {
			got = append(got, n)
		}
	}
	if len(got) == 0 {
		return []int{0}
	}
	return got
}

func (r RelayConfig) check() error {
	if _, port, err := net.SplitHostPort(r.Endpoint); err != nil || port == "" {
		return errors.New("relay.endpoint must be the relay's host:port: jobs need the relay, so none runs without it")
	}
	if len(r.More) >= maxRelays {
		return fmt.Errorf("relay.more_endpoints has more than %d", maxRelays-1)
	}
	for i, each := range r.More {
		if _, port, err := net.SplitHostPort(each); err != nil || port == "" || each == r.Endpoint || slices.Contains(r.More[:i], each) {
			return errors.New("relay.more_endpoints must be other servers of the same relay, each as host:port and once")
		}
	}
	if _, err := wireguardKey(r.PublicKey); err != nil {
		return errors.New("relay.public_key isn't a WireGuard key")
	}
	seen := map[string]bool{}
	for _, s := range r.Addresses {
		if _, err := relayAddress(s); err != nil {
			return fmt.Errorf("relay.addresses: %w. The relay's operator gives one to each GPU", err)
		}
		if seen[s] {
			return fmt.Errorf("relay.addresses has %s twice: each GPU needs its own", s)
		}
		seen[s] = true
	}
	if len(seen) == 0 {
		return errors.New("relay.addresses is empty: each GPU needs a place at the relay")
	}
	return nil
}

func readAgentConfig(path string) (*AgentConfig, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return parseAgentConfig(data)
}

func parseAgentConfig(data []byte) (*AgentConfig, error) {
	c := &AgentConfig{ReserveMemoryGB: 8, ReserveCPUs: 1, ReserveDiskGB: 20, ProcessesPerGPU: 4096, ImageCacheGB: 100, SharedKeepDays: 14}
	d := json.NewDecoder(bytes.NewReader(data))
	d.DisallowUnknownFields() // a misspelt reserve or network must not pass for a set one
	if err := d.Decode(c); err != nil {
		return nil, fmt.Errorf("the configuration can't be read: %w", err)
	}
	u, err := url.Parse(c.KraterURL)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" {
		return nil, errors.New("krater_url must be Krater's https address")
	}
	c.KraterURL = strings.TrimSuffix(c.KraterURL, "/")
	if c.SiteNetworks == nil {
		return nil, errors.New("site_networks is missing: list the site's networks that jobs must not reach, or [] if the " +
			"machine's own routes show all of them")
	}
	if _, err := planNetwork(nil, *c.SiteNetworks, c.Resolvers); err != nil {
		return nil, err
	}
	if err := c.Relay.check(); err != nil {
		return nil, err
	}
	if u, err := url.Parse(c.EchoURL); err != nil || u.Scheme != "https" || u.Host == "" {
		return nil, errors.New("echo_url must be an https address that answers with the caller's address")
	}
	if err := checkImageKeys(c.ImageKeys); err != nil {
		return nil, err
	}
	if c.ReserveMemoryGB < 1 || c.ReserveCPUs < 0 || c.ReserveDiskGB < 5 || c.ProcessesPerGPU < 64 || c.ImageCacheGB < 1 {
		return nil, errors.New("a reserve or limit is too small: reserve_memory_gb 1, reserve_disk_gb 5, processes_per_gpu 64 " +
			"and image_cache_gb 1 are the least")
	}
	if c.SharedGB < 0 || c.SharedKeepDays < 1 {
		return nil, errors.New("shared_gb can't be below 0, and shared_keep_days not below 1")
	}
	return c, nil
}

// readToken reads the site's token from the file systemd gives the service (LoadCredential), or a file only this user
// can read.
func readToken(path string, credential bool) (string, error) {
	info, err := os.Stat(path)
	if err != nil {
		return "", errors.New("the site's token file can't be read")
	}
	others := os.FileMode(0o077)
	if credential {
		others = 0o007 // systemd lets the service's user in with an access list, which shows as the group's rights
	}
	if info.Mode().Perm()&others != 0 {
		return "", errors.New("other users can read the site's token file: chmod 600 it")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return "", errors.New("the site's token file can't be read")
	}
	token := strings.TrimSpace(string(data))
	if token == "" || strings.ContainsAny(token, " \t\n\r") {
		return "", errors.New("the site's token file doesn't hold one token")
	}
	return token, nil
}
