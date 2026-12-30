package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

const (
	keyA = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
	keyB = "AQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)

func good() Config {
	slot := Limits{100, 1000, 100, 4096, 6, 1}
	all := Limits{100, 1000, 100, 8192, 10, 2}
	return Config{ListenPort: 51820, PrivateKeyFile: "/key", Uplink: "eth0", HostAddresses: []string{"45.0.0.1"}, Limits: slot, LogDays: 30, PerMachine: 2,
		Total: Total{Limits: all, MinFreeMBytes: 100}, Cut: Cut{600, 1000, 1500},
		Peers: []Peer{{"slot-1", keyA, "198.18.0.2"}, {"slot-2", keyB, "198.18.0.3"}}}
}

func TestAWrongConfigurationIsRefused(t *testing.T) {
	if c := good(); c.check() != nil {
		t.Fatal(c.check())
	}
	for want, change := range map[string]func(*Config){
		"listen_port":               func(c *Config) { c.ListenPort = 0 },
		"uplink":                    func(c *Config) { c.Uplink = `eth0" accept` },
		"private_key_file":          func(c *Config) { c.PrivateKeyFile = "" },
		"limits must":               func(c *Config) { c.Limits.PacketsPerSecond = 0 },
		"total must":                func(c *Config) { c.Total.MBytesPerSecond = 0 },
		"gbytes_per_month":          func(c *Config) { c.Total.GBytesPerMonth = 0 },
		"total.connections must be": func(c *Config) { c.Total.Connections = 8191 },
		"slots_per_machine must be": func(c *Config) { c.PerMachine = 3 },
		"in cut":                    func(c *Config) { c.Cut.DayTotal = 0 },
		"host_addresses is missing": func(c *Config) { c.HostAddresses = nil },
		`"x } chain" isn't`:         func(c *Config) { c.HostAddresses = []string{"x } chain"} },
		"outgoing_address":          func(c *Config) { c.Outgoing = "x } chain" },
		"IPv4 network":              func(c *Config) { c.Blocked = []string{"0.0.0.0/0"} },
		"no peers":                  func(c *Config) { c.Peers = nil },
		"more than 64 peers":        func(c *Config) { c.Peers = make([]Peer, 65) },
		"a name has":                func(c *Config) { c.Peers[0].Name = "a } chain" },
		"isn't a WireGuard key":     func(c *Config) { c.Peers[0].PublicKey = "x" },
		"isn't in 198.18.0.0/15":    func(c *Config) { c.Peers[0].Address = "100.64.0.2" }, // the tailnet's range
		"or is the relay's own":     func(c *Config) { c.Peers[0].Address = jobSide },
		"the machines of a cluster": func(c *Config) { c.Peers[0].Address = "198.19.0.2" },
		"has the same address":      func(c *Config) { c.Peers[1].Address = "198.18.0.2" },
		"has the same key":          func(c *Config) { c.Peers[1].PublicKey = keyA },
		"has the same name":         func(c *Config) { c.Peers[1].Name = "slot-1" },
	} {
		c := good()
		change(&c)
		if err := c.check(); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("got %v, want an error that says %q", err, want)
		}
	}
}

func written(t *testing.T, name, text string, mode os.FileMode) string {
	path := filepath.Join(t.TempDir(), name)
	if err := errors.Join(os.WriteFile(path, []byte(text), 0o600), os.Chmod(path, mode)); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestAnUnknownFieldIsRefused(t *testing.T) {
	if _, err := readConfig(written(t, "c", `{"listen_prot": 1}`, 0o600)); err == nil || !strings.Contains(err.Error(), "listen_prot") {
		t.Errorf("got %v", err)
	}
}

// The networks in `blocked` can be a site's own.
func TestBlockedNetworksStayWithTheRelay(t *testing.T) {
	const secret = "45.77.0.0/24"
	config := func(fields string) string {
		return `{"listen_port":51820,"private_key_file":"/k","uplink":"eth0","host_addresses":["45.0.0.1"],"total":{"gbytes_per_month":100},
			"peers":[{"name":"a","public_key":"` + keyA + `","address":"198.18.0.2"},{"name":"b","public_key":"` + keyB + `","address":"198.18.0.3"}],` + fields + `}`
	}
	c, err := readConfig(written(t, "c", config(`"blocked":["`+secret+`"]`), 0o640))
	if err != nil || strings.Contains(c.fill(insideRules), secret) || !strings.Contains(c.fill(hostRules), secret) {
		t.Fatalf("%v", err)
	}
	for network, want := range map[string]bool{secret: true, "45.77.0.9/32": true, "10.1.0.0/16": true, "45.77.0.0/23": false,
		"45.77.1.0/24": false, "45.77.0.9": false, "::/0": false, "": false} {
		if c.blocks(network) != want {
			t.Errorf("blocks(%q) isn't %v", network, want)
		}
	}
	if c.PerMachine != 2 || c.Limits.GBytesPerMonth != 50 || c.Limits.LogMBytes != 2000 {
		t.Errorf("a slot's share is %+v", c.Limits)
	}
	if _, err := readConfig(written(t, "c", config(`"blocked":["`+secret+`"]`), 0o644)); err == nil {
		t.Error("anyone can read it")
	}
	for mode, fine := range map[os.FileMode]bool{0o640: true, 0o644: false} {
		c, err := readConfig(written(t, "c", config(`"blocked_file":"`+written(t, "b", secret+"\n", mode)+`"`), 0o644))
		if (err == nil) != fine || (fine && !slices.Contains(c.Blocked, secret)) {
			t.Errorf("mode %o: %v", mode, err)
		}
	}
	_, err = readConfig(written(t, "c", config(`"blocked":["45.77.0.9/24"]`), 0o600))
	if err == nil || strings.Contains(err.Error(), "45.77") {
		t.Errorf("the journal would have: %v", err)
	}
}

func TestAKeyThatOthersCanReadIsRefused(t *testing.T) {
	c := good()
	c.PrivateKeyFile = written(t, "key", keyA+"\n", 0o600)
	if key, err := c.privateKey(); err != nil || key != keyA {
		t.Errorf("%q, %v", key, err)
	}
	_ = os.Chmod(c.PrivateKeyFile, 0o644)
	if _, err := c.privateKey(); err == nil {
		t.Error("a key that anyone can read was accepted")
	}
	c.PrivateKeyFile = written(t, "key", "SECRET but no key", 0o600)
	if _, err := c.privateKey(); err == nil || strings.Contains(err.Error(), "SECRET") {
		t.Errorf("got %v", err)
	}
}

func TestEachSlotHasItsOwnPorts(t *testing.T) {
	c := good()
	for n, want := range map[int]int{1: 16384, 2: 8192, 3: 4096, 16: 1024, 64: 256} {
		if c.Peers = make([]Peer, n); c.portsEach() != want {
			t.Errorf("%d peers have %d ports each", n, c.portsEach())
		}
	}
	c = good()
	inner, host := c.fill(insideRules), c.fill(hostRules)
	for _, want := range []string{"198.18.0.2 oifname \"out0\" meta l4proto { tcp, udp } masquerade to :16384-24575",
		"198.18.0.3 oifname \"out0\" meta l4proto { tcp, udp } masquerade to :24576-32767"} {
		if !strings.Contains(inner, want) {
			t.Errorf("no %q", want)
		}
	}
	if !strings.Contains(host, "th sport & 0xe000 ") {
		t.Error("the host doesn't know the slots by their ports")
	}
}

// watching gives a watcher on a folder of its own, and the addresses it cut off.
func watching(t *testing.T) (*watcher, *[]string) {
	*stateDir, *logDir = t.TempDir(), t.TempDir()
	s, err := readState()
	if err != nil {
		t.Fatal(err)
	}
	c, cut := good(), []string{}
	w := &watcher{c: &c, s: s, last: map[string]int64{}, reached: map[string]*destinations{}, alert: func(text, _ string) { t.Log(text) },
		cutPeer: func(p Peer) error { cut = append(cut, p.Name); return nil }}
	w.newMinute(noon)
	return w, &cut
}

const plenty = 1000 * gb // of free disk

var noon = time.Date(2026, 12, 21, 12, 0, 0, 0, time.UTC)

func TestASlotThatScansIsCutOffAndStaysSo(t *testing.T) {
	w, cut := watching(t)
	one, two := w.c.Peers[0], w.c.Peers[1]
	for i := range w.c.Cut.Destinations + 5 {
		if err := w.connected(two, fmt.Sprint("45.0.0.", i)); err != nil {
			t.Fatal(err)
		}
		_ = w.connected(one, "45.0.0.1") // the same address again and again is no scan
	}
	if !slices.Equal(*cut, []string{"slot-2"}) {
		t.Errorf("cut off: %v", *cut)
	}
	if s, err := readState(); err != nil || s.Cut["slot-2"] == "" || s.Cut["slot-1"] != "" {
		t.Errorf("after a restart: %+v, %v", s, err)
	}
	if err := resume(0); err != nil {
		t.Fatal(err)
	}
	if s, _ := readState(); len(s.Cut) != 0 {
		t.Errorf("after resume: %+v", s)
	}
}

func TestASlowScanIsCutOffToo(t *testing.T) {
	w, cut := watching(t)
	scan := func(day, addresses int) {
		for i := range addresses { // ten in a minute
			if i%10 == 0 {
				w.newMinute(noon.AddDate(0, 0, day).Add(time.Duration(i/10) * time.Minute))
			}
			_ = w.connected(w.c.Peers[0], fmt.Sprint(day, ".", i))
		}
	}
	scan(0, 1000)
	scan(1, 1000)
	if len(*cut) != 0 {
		t.Fatal("1000 addresses a day are allowed")
	}
	scan(2, 1501)
	if len(*cut) != 1 {
		t.Errorf("cut off: %v", *cut)
	}
}

func TestRefusedPacketsCountByTheMinute(t *testing.T) {
	w, cut := watching(t)
	total := int64(0)
	for i := range 10 { // 100 a minute, for ten minutes
		total += 100
		if err := w.count(noon.Add(time.Duration(i)*time.Minute), map[string]counter{"refused-slot-1": {Packets: total}}, nil, plenty); err != nil {
			t.Fatal(err)
		}
	}
	if len(*cut) != 0 {
		t.Fatalf("cut off: %v", *cut)
	}
	_ = w.count(noon.Add(10*time.Minute+time.Second), map[string]counter{"refused-slot-1": {Packets: total + 601}}, nil, plenty)
	if !slices.Equal(*cut, []string{"slot-1"}) {
		t.Errorf("cut off: %v", *cut)
	}
}

// Each slot may use 6 GB and all together 10.
func TestASlotThatUsedItsShareOfTheMonthIsCutOffAlone(t *testing.T) {
	w, cut := watching(t)
	if err := w.count(noon, map[string]counter{"up-slot-1": {Bytes: 4 * gb}, "down-slot-1": {Bytes: 3 * gb}, "up-slot-2": {Bytes: gb}}, nil, plenty); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(*cut, []string{"slot-1"}) {
		t.Errorf("cut off: %v", *cut)
	}
	if err := resume(4); err != nil {
		t.Fatal(err)
	}
	w.s, _ = readState()
	if err := w.count(noon, map[string]counter{"up-slot-1": {Bytes: 6 * gb}, "down-slot-1": {Bytes: 3 * gb}, "up-slot-2": {Bytes: gb}}, nil, plenty); err != nil || len(*cut) != 1 {
		t.Errorf("9 GB with 4 more allowed: %v, %v", *cut, err)
	}
}

func TestTheMonthsTotalStopsTheRelayAndANewMonthStartsAtZero(t *testing.T) {
	w, _ := watching(t)
	step := func(at time.Time, one, two int64) error {
		return w.count(at, map[string]counter{"up-slot-1": {Bytes: one * gb}, "down-slot-2": {Bytes: two * gb}}, nil, plenty)
	}
	if err := step(noon, 4, 5); err != nil {
		t.Fatal(err)
	}
	if err := step(noon.AddDate(0, 1, 0), 8, 5); err != nil {
		t.Fatalf("4 GB in a new month: %v", err)
	}
	if err := step(noon, 8, 9); err != nil || w.s.Bytes != 8*gb {
		t.Errorf("a clock that goes back changed the count to %d: %v", w.s.Bytes, err)
	}
	if err := step(noon.AddDate(0, 1, 0), 8, 12); !errors.Is(err, errStopped) {
		t.Errorf("11 GB: %v", err)
	}
	if s, _ := readState(); s.Stopped == "" {
		t.Error("a restart forgets that it stopped")
	}
}

func TestTheLogCantFillTheDisk(t *testing.T) {
	w, cut := watching(t)
	if err := w.count(noon, nil, map[string]int64{"slot-2": mb + 1}, plenty); err != nil || !slices.Equal(*cut, []string{"slot-2"}) {
		t.Errorf("a slot with more than its share: %v, %v", *cut, err)
	}
	if err := w.count(noon, nil, map[string]int64{"slot-1": mb, "slot-2": mb + 1}, plenty); !errors.Is(err, errStopped) {
		t.Errorf("more than all may have: %v", err)
	}
	w, _ = watching(t)
	if err := w.count(noon, nil, nil, 99*mb); !errors.Is(err, errStopped) {
		t.Errorf("a disk that is almost full: %v", err)
	}
}

func TestAStateFileThatCantBeReadIsAnError(t *testing.T) {
	watching(t)
	_ = os.WriteFile(statePath(), []byte("{"), 0o600)
	if _, err := readState(); err == nil {
		t.Error("the relay would start as if it had never stopped")
	}
}

func TestTheConnectionLogAnswersWhoWasThereAndForgetsInTime(t *testing.T) {
	watching(t)
	c := connection{protocol: "tcp", from: "198.18.0.2", to: "45.0.0.9", toPort: 443, port: 20123}
	end := c
	end.ended = true
	var l connectionLog
	for _, day := range []int{-31, -30, 0} {
		if err := l.write(noon.AddDate(0, 0, day), "slot-1", c); err != nil {
			t.Fatal(err)
		}
	}
	_ = l.write(noon, "slot-1", end)
	size, err := tidyLogs(noon, 30)
	files, _ := filepath.Glob(filepath.Join(*logDir, "*"))
	if err != nil || len(files) != 2 || size["slot-1"] == 0 || len(size) != 1 {
		t.Errorf("%v, %v, %v", files, size, err)
	}
	data, _ := os.ReadFile(filepath.Join(*logDir, "connections-slot-1-2026-12-21.log"))
	if string(data) != "2026-12-21T12:00:00Z slot-1 tcp port 20123 to 45.0.0.9 port 443\n"+
		"2026-12-21T12:00:00Z slot-1 end of tcp port 20123 to 45.0.0.9 port 443\n" {
		t.Errorf("%q", data)
	}
	if info, _ := os.Stat(files[0]); info.Mode().Perm() != 0o600 {
		t.Errorf("others can read it: %v", info.Mode())
	}
}

// An event as a kernel sent it, up to the parts that the relay reads.
func TestTheKernelsEventsAreRead(t *testing.T) {
	attribute := func(kind byte, value ...byte) []byte {
		return append([]byte{byte(len(value) + 4), 0, kind, 0}, value...)
	}
	nested := func(kind byte, parts ...[]byte) []byte { return attribute(kind, slices.Concat(parts...)...) }
	padded := func(a []byte) []byte { return append(a, make([]byte, (4-len(a)%4)%4)...) }
	tuple := func(kind byte, from, to [4]byte, fromPort, toPort uint16) []byte {
		return nested(kind, nested(1, attribute(1, from[:]...), attribute(2, to[:]...)),
			nested(2, padded(attribute(1, 6)), padded(attribute(2, byte(fromPort>>8), byte(fromPort))), padded(attribute(3, byte(toPort>>8), byte(toPort)))))
	}
	job, web, relay := [4]byte{198, 18, 0, 2}, [4]byte{45, 0, 0, 9}, [4]byte{169, 254, 198, 2}
	data := slices.Concat([]byte{2, 0, 0, 0}, tuple(1, job, web, 40000, 443), tuple(2, web, relay, 443, 20123), attribute(3, 0, 0, 0, 8))
	want := connection{protocol: "tcp", from: "198.18.0.2", to: "45.0.0.9", toPort: 443, port: 20123}
	if c, ok := parseConnection(1<<8, data); !ok || c != want {
		t.Errorf("%+v, %v", c, ok)
	}
	want.ended = true
	if c, ok := parseConnection(1<<8|2, data); !ok || c != want {
		t.Errorf("%+v, %v", c, ok)
	}
	for n := range data { // part of one is no reason to end
		_, _ = parseConnection(1<<8, data[:n])
	}
	if _, ok := parseConnection(2<<8, data); ok {
		t.Error("another kind of message counts")
	}
}

func TestAJobThatEndedIsNoticedOnce(t *testing.T) {
	peers := good().Peers
	s := silence{}
	at := func(minutes float64, one, two int) []Peer {
		return s.ended(noon.Add(time.Duration(minutes*float64(time.Minute))), fmt.Sprintf("%s\t%d\t5\n%s\t%d\t5\n", keyA, one, keyB, two), peers)
	}
	if len(at(0, 10, 10)) != 0 || len(at(1, 20, 10)) != 0 {
		t.Error("too early")
	}
	if got := at(2, 30, 10); !slices.Equal(got, peers[1:]) {
		t.Errorf("%v", got)
	}
	if got := at(3, 40, 10); len(got) != 0 {
		t.Errorf("again: %v", got)
	}
	s.again(peers[1])
	if got := at(3.1, 50, 10); !slices.Equal(got, peers[1:]) {
		t.Errorf("after a failure: %v", got)
	}
}

func TestTheMetricsNameSlotsAndNoDestination(t *testing.T) {
	w, _ := watching(t)
	counters, err := parseCounters(`{"nftables":[{"metainfo":{"version":"1"}},{"counter":{"family":"inet","name":"up-slot-1","packets":3,"bytes":1500}},
		{"counter":{"name":"new-slot-1","packets":12,"bytes":0}}]}`)
	if err != nil {
		t.Fatal(err)
	}
	_ = w.connected(w.c.Peers[0], "45.0.0.9")
	text := w.metrics(noon, counters, map[string]int64{"slot-1": 7})
	for _, want := range []string{`krater_relay_bytes_total{slot="slot-1",direction="up"} 1500`, `krater_relay_connections_total{slot="slot-1"} 12`,
		"krater_relay_up 1", "krater_relay_stopped 0", "krater_relay_log_bytes 7"} {
		if !strings.Contains(text, want+"\n") {
			t.Errorf("no %q in\n%s", want, text)
		}
	}
	if strings.Contains(text, "45.0.0.9") {
		t.Error("a destination is in the metrics")
	}
}
