package main

import (
	"encoding/base64"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"strings"
	"time"
)

// jobSpecVersion is the version of job.json that this runner reads. The agent that writes it is installed on the
// machine and the runner comes from Krater, so the two can differ: the runner refuses a version it doesn't know.
const jobSpecVersion = 1

// JobSpec is <job folder>/job.json: how the machine's agent tells the runner what to run, and within what. The job's
// token is not in it but in env.json beside it.
type JobSpec struct {
	Version      int         `json:"version"`
	SIF          string      `json:"sif"`
	SIFBytes     int64       `json:"sif_bytes"` // the file's size and hash, as Krater named them
	SIFSHA256    string      `json:"sif_sha256"`
	Cgroup       string      `json:"cgroup"`
	GPUs         []GPUDevice `json:"gpus"`
	Limits       Limits      `json:"limits"`
	SiteNetworks []string    `json:"site_networks"`
	Resolvers    []string    `json:"resolvers"`
	Shared       string      `json:"shared"`       // the project's shared folder on the host; blank: none
	SharedScope  string      `json:"shared_scope"` // machine: one that other machines share isn't supported
	Relay        RelaySpec   `json:"relay"`
	// The cluster's folder on the host for copies of checkpoints (copies.go); blank: none. An older agent doesn't write it.
	Copies string `json:"copies,omitempty"`
	// The machine's store of public models (modelstore.go); blank: none. An older agent doesn't write it.
	Models string `json:"models,omitempty"`
}

// The job folder on the host. Only data, work and models are ever in the sandbox.
//
//	job.json, env.json, stop-by   from the agent
//	data/                         /krater: checkpoints, outputs, inputs
//	work/                         /tmp and /var/tmp
//	state/                        the runner's own state and the job's log
//	run/                          files for one start of Apptainer
//	models/                       /.krater/models, read-only: the job's own names for files of public models

// stopLead is how long before the machine must be free the job is asked to stop: 30 s for the command, two minutes
// for the last uploads, and some room.
const stopLead = 3*time.Minute + 30*time.Second

// GPUDevice is one of the job's GPUs: the driver's own name for it and its device file's number.
type GPUDevice struct {
	UUID  string `json:"uuid"`
	Minor int    `json:"minor"`
}

// Limits of one job.
type Limits struct {
	MemoryBytes int64   `json:"memory_bytes"`
	CPUs        float64 `json:"cpus"`
	Processes   int64   `json:"processes"`
	DiskBytes   int64   `json:"disk_bytes"`
	// What the project's shared folder may hold, for all its jobs on this machine together.
	SharedBytes int64 `json:"shared_bytes"`
	// What the folder for copies may hold.
	CopiesBytes int64 `json:"copies_bytes,omitempty"`
	// What the machine's store of models may hold.
	ModelsBytes int64 `json:"models_bytes,omitempty"`
	// Free space and files that must stay on the job folder's disk, whoever uses them up.
	DiskReserve int64 `json:"disk_reserve_bytes"`
}

// RelaySpec is one GPU's place at the relay.
type RelaySpec struct {
	Endpoint string `json:"endpoint"` // host:port. The site's setting, without a default
	// Other servers that are the same relay, with its key and places: the job goes on over one of them when the first
	// doesn't answer. Usually none.
	More      []string `json:"more_endpoints,omitempty"`
	PublicKey string   `json:"public_key"` // the relay's
	KeyFile   string   `json:"key_file"`   // this place's own, made on this machine
	Address   string   `json:"address"`    // this place's own, inside the tunnel
}

// jobRange has the relay and its places: a range for benchmarks, which no real network and no tailnet uses.
var jobRange = netip.MustParsePrefix("198.18.0.0/15")

const relayInside = "198.18.0.1" // the relay's own, inside the tunnel

// relayAddress reads the address of a place at the relay. relay/config.go has the same rule.
func relayAddress(text string) (netip.Addr, error) {
	a, err := netip.ParseAddr(text)
	switch {
	case err != nil || !jobRange.Contains(a) || a.String() != text:
		return a, fmt.Errorf("%q isn't an address in %s", text, jobRange)
	case text == relayInside:
		return a, fmt.Errorf("%s is the relay's own address", text)
	case clusterRange.Contains(a):
		return a, fmt.Errorf("%s is in %s, which the machines of a cluster use to reach each other", text, clusterRange)
	}
	return a, nil
}

func wireguardKey(text string) (string, error) {
	text = strings.TrimSpace(text)
	if key, err := base64.StdEncoding.DecodeString(text); err != nil || len(key) != 32 {
		return "", errors.New("not a WireGuard key")
	}
	return text, nil
}

// Apptainer takes binds as source:destination:options lists.
var plainPath = regexp.MustCompile(`^/[A-Za-z0-9._/+-]+$`)

// unescapeMount undoes the kernel's way of writing a path in its list of mounts.
func unescapeMount(s string) string {
	return strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`).Replace(s)
}
