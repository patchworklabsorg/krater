// krater-relay is the way out for the jobs of partner compute (docs/compute/relay.md): each job's traffic comes here over
// WireGuard and leaves from this machine's address, so that nobody learns where the partner is. The kernel's WireGuard
// and nftables carry the traffic, in a network namespace of the relay's own (inner.go). This program sets them up (here),
// counts, writes down who connected where, and stops the relay when a limit is passed (watch.go). It never sees what is
// in a connection.
package main

import (
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const usage = `usage: krater-relay [-config file] check | rules | host-rules | run | host | up <pid> | down | ended | resume [GB]

check        read the configuration and try the rules
run          make a network namespace, load its rules, count, log and stop (the service's main process, not root)
host         end a slot's connections in the host's table when 'run' asks (krater-relay-host.service)
up <pid>     as root: join the namespace of that service to the host and to the machines
down         as root: take away what is on the host
ended        say in the metrics that the relay isn't up
resume [GB]  as root, with the service stopped: forget why the relay stopped and which slots are cut off. With a number,
             each slot and all together may use so much more this month. Where the log's size was the reason, the slot (or
             all) may have as much log again, until the old days are deleted`

var (
	configPath = flag.String("config", "/etc/krater-relay/config.json", "the relay's configuration")
	stateDir   = flag.String("state", "/var/lib/krater-relay", "what must outlast a restart")
	logDir     = flag.String("logs", "/var/log/krater-relay", "the connection log")
	runDir     = flag.String("run", "/run/krater-relay", "the metrics file")
	hostSocket = flag.String("host-socket", "/run/krater-relay-host/socket", "where `run` asks `host`")
	every      = flag.Duration("every", 10*time.Second, "how often to count")
)

// exitStopped is the end of `run` when a limit stopped the relay: the service isn't started again by itself.
const exitStopped = 3

// portWait is how long `up` waits for the machines' port. It is less than what systemd gives a start.
const portWait = 20 * time.Second

func main() {
	flag.Usage = func() { fmt.Fprintln(os.Stderr, usage) }
	flag.Parse()
	err := command(flag.Args())
	if err == nil {
		return
	}
	fmt.Fprintln(os.Stderr, "krater-relay:", err)
	if errors.Is(err, errStopped) {
		os.Exit(exitStopped)
	}
	os.Exit(1)
}

func command(args []string) error {
	if len(args) == 0 || len(args) > 2 || (args[0] == "up" && len(args) != 2) || (args[0] != "up" && args[0] != "resume" && len(args) != 1) {
		return errors.New(usage)
	}
	number := 0
	if len(args) == 2 {
		var err error
		if number, err = strconv.Atoi(args[1]); err != nil || number < 1 {
			return errors.New(usage)
		}
	}
	switch args[0] { // these work without a configuration that is right
	case "down":
		return down()
	case "ended":
		return writeMetrics("krater_relay_up 0\n")
	case "resume":
		return resume(number)
	}
	c, err := readConfig(*configPath)
	if err != nil {
		return err
	}
	switch args[0] {
	case "check":
		if _, err := c.privateKey(); err != nil {
			return err
		}
		if err := c.hostIsReady(); err != nil {
			return err
		}
		return errors.Join(loadRules(c.fill(insideRules), "--check"), loadRules(c.fill(hostRules), "--check"))
	case "rules":
		fmt.Print(c.fill(insideRules))
		return nil
	case "host-rules":
		fmt.Print(c.fill(hostRules))
		return nil
	case "run":
		return c.run()
	case "inner":
		return c.inner()
	case "host":
		return c.host()
	case "up":
		return c.up(number)
	}
	return errors.New(usage)
}

func run(stdin, name string, args ...string) error {
	_, err := output(stdin, name, args...)
	return err
}

func output(stdin, name string, args ...string) (string, error) {
	cmd := exec.Command(name, args...)
	cmd.Stdin = strings.NewReader(stdin)
	out, err := cmd.CombinedOutput()
	if err != nil {
		return "", fmt.Errorf("%s %s: %w: %s", name, strings.Join(args, " "), err, strings.TrimSpace(string(out)))
	}
	return string(out), nil
}

// loadRules says nothing of what nft says: it quotes the rules, and with them the networks that only the config has.
func loadRules(rules string, flags ...string) error {
	if run(rules, "nft", append(flags, "-f", "-")...) != nil {
		return errors.New("nft doesn't take the rules: `krater-relay rules | nft --check -f -` says why, and so for host-rules")
	}
	return nil
}

// hostIsReady looks at what the relay needs and won't change by itself on a machine that others use too.
func (c *Config) hostIsReady() error {
	for name, want := range map[string]func(int) error{
		"net.ipv4.conf." + strings.ReplaceAll(c.Uplink, ".", "/") + ".forwarding": func(n int) error {
			if n != 1 {
				return errors.New("the host doesn't forward packets on its uplink: docs/compute/relay.md says what to set")
			}
			return nil
		},
		// The jobs' connections are also in the host's table. It must keep plenty of room for the host's own.
		"net.netfilter.nf_conntrack_max": func(n int) error {
			if c.Total.Connections > n/8 {
				return fmt.Errorf("total.connections is more than an eighth of what the host can track (%d)", n)
			}
			return nil
		},
	} {
		out, err := output("", "sysctl", "-n", name)
		if err != nil {
			return err
		}
		n, err := strconv.Atoi(strings.TrimSpace(out))
		if err == nil {
			err = want(n)
		}
		if err != nil {
			return err
		}
	}
	return nil
}

// up joins the namespace of the service with this main process, which has its rules by now, to the host and to the
// machines. When the service ends, the kernel takes the namespace away with all links in it, so there is no relay
// without the program that watches it.
func (c *Config) up(pid int) error {
	key, err := c.privateKey()
	if err != nil {
		return err
	}
	if err := c.hostIsReady(); err != nil {
		return err
	}
	namespace, err := innerNamespace(pid)
	if err != nil {
		return err
	}
	defer namespace.Close()
	path := fmt.Sprintf("/proc/%d/fd/%d", os.Getpid(), namespace.Fd())
	inRelay := func(stdin string, command ...string) error {
		return run(stdin, "nsenter", append([]string{"--net=" + path, "--"}, command...)...)
	}
	if err := inRelay("", "nft", "list", "chain", "inet", "krater_relay", "from_job"); err != nil {
		return errors.New("the relay's own rules aren't there")
	}
	if err := down(); err != nil { // what an earlier start left
		return err
	}
	host := func(command ...string) func() error {
		return func() error { return run("", command[0], command[1:]...) }
	}
	relay := func(command ...string) func() error { return func() error { return inRelay("", command...) } }
	steps := []func() error{
		func() error { return loadRules(c.fill(hostRules)) },
		host("ip", "link", "add", hostUp, "type", "veth", "peer", "name", inside, "netns", path),
		host("sysctl", "-qw", "net.ipv6.conf."+hostUp+".disable_ipv6=1", "net.ipv4.conf."+hostUp+".forwarding=1"),
		host("ip", "addr", "add", hostAddress+"/30", "dev", hostUp),
		host("ip", "link", "set", hostUp, "up"),
		relay("sysctl", "-qw", "net.ipv6.conf.all.disable_ipv6=1", "net.ipv4.ip_forward=1"),
		relay("ip", "addr", "add", insideAddress+"/30", "dev", inside),
		relay("ip", "link", "set", inside, "up"),
		relay("ip", "route", "add", "default", "via", hostAddress),
		// Made on the host, so its encrypted side stays there: the machines reach it at the host's address and port. What
		// comes out of it is in the relay's namespace only.
		host("ip", "link", "add", link, "type", "wireguard"),
		host("ip", "link", "set", link, "netns", path),
		func() error { return inRelay(c.wireguard(key), "wg", "setconf", link, "/dev/stdin") },
		relay("ip", "addr", "add", jobSide+"/32", "dev", link),
		// The kernel takes an earlier start's link away a moment after its service ended, and it holds the port until then.
		func() error {
			up := relay("ip", "link", "set", link, "mtu", fmt.Sprint(mtu), "up")
			err := up()
			for end := time.Now().Add(portWait); err != nil && strings.Contains(err.Error(), "Address already in use") && time.Now().Before(end); err = up() {
				time.Sleep(200 * time.Millisecond)
			}
			return err
		},
	}
	for _, p := range c.Peers {
		steps = append(steps, relay("ip", "route", "add", p.Address+"/32", "dev", link))
	}
	if c.IPTables {
		for _, rule := range c.iptablesRules() {
			steps = append(steps, host(append([]string{"iptables", "-w", "-I", "FORWARD"}, rule...)...))
		}
	}
	for _, step := range steps {
		if err := step(); err != nil {
			return errors.Join(err, down())
		}
	}
	return nil
}

// innerNamespace opens the network namespace of `inner`, and keeps it open: what is checked here is what `up` uses. The
// service isn't trusted: it must not be able to have root do these steps in the host's namespace.
func innerNamespace(pid int) (*os.File, error) {
	lists, _ := filepath.Glob(fmt.Sprintf("/proc/%d/task/*/children", pid))
	var children []string
	for _, path := range lists {
		data, _ := os.ReadFile(path)
		children = append(children, strings.Fields(string(data))...)
	}
	if len(children) != 1 {
		return nil, errors.New("this isn't the main process of the relay's service")
	}
	f, err := os.Open("/proc/" + children[0] + "/ns/net")
	if err != nil {
		return nil, err
	}
	theirs, err := f.Stat()
	ours, err2 := os.Stat("/proc/self/ns/net")
	first, err3 := os.Stat("/proc/1/ns/net")
	if err := errors.Join(err, err2, err3); err != nil {
		f.Close()
		return nil, err
	}
	if os.SameFile(theirs, ours) || os.SameFile(theirs, first) {
		f.Close()
		return nil, errors.New("the relay has no network namespace of its own")
	}
	return f, nil
}

// iptablesRules let the relay's traffic through where Docker has iptables drop all that it didn't ask for. What the
// relay itself lets through is decided in the table above, which each packet passes first.
func (c *Config) iptablesRules() [][]string {
	mark := []string{"-m", "comment", "--comment", hostUp, "-j", "ACCEPT"}
	return [][]string{
		append([]string{"-i", hostUp, "-o", c.Uplink}, mark...),
		append([]string{"-i", c.Uplink, "-o", hostUp, "-m", "conntrack", "--ctstate", "ESTABLISHED,RELATED"}, mark...),
	}
}

// down takes the link away first, and the rules only when it is gone: as long as something could be forwarded, they are
// there. The kernel takes links away too, when the namespace ends, so one that is gone after all is no error.
func down() error {
	var wrong []error
	there := func(name string) bool { return run("", "ip", "link", "show", name) == nil }
	for _, name := range []string{hostUp, link} { // the second is on the host only if `up` ended halfway
		if there(name) {
			if err := run("", "ip", "link", "del", name); err != nil && there(name) {
				wrong = append(wrong, err)
			}
		}
	}
	linksGone := len(wrong) == 0
	if listed, err := output("", "iptables", "-w", "-S", "FORWARD"); err == nil {
		for _, rule := range strings.Split(listed, "\n") {
			if strings.HasPrefix(rule, "-A FORWARD ") && strings.Contains(rule, "--comment "+hostUp+" ") {
				if err := run("", "iptables", append([]string{"-w", "-D"}, strings.Fields(rule)[1:]...)...); err != nil {
					wrong = append(wrong, err)
				}
			}
		}
	}
	if linksGone {
		wrong = append(wrong, run("table inet krater_relay\ndelete table inet krater_relay\n", "nft", "-f", "-"))
	}
	return errors.Join(wrong...)
}
