package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"golang.org/x/crypto/ssh"
)

// shellJob is a job with a shell in the real sandbox, and a stand-in for Krater and its gateway.
func shellJob(t *testing.T, image string) (*hostJob, *fakeKrater) {
	t.Helper()
	f := newFakeKrater(t)
	f.shell, f.shellIn = true, make(chan shellVisit, 5)
	j := newHostJob(t, f)
	if image != "" {
		j.image(testImage(t, image))
	}
	return j, f
}

// begin runs the job's command beside the test, and makes sure that it is over when the test is.
func (j *hostJob) begin(command string) <-chan int {
	ended, over := make(chan int, 1), make(chan struct{})
	go func() { defer close(over); ended <- j.run(command) }()
	j.t.Cleanup(func() {
		j.stopBy(time.Now())
		select {
		case <-over:
		case <-time.After(time.Minute):
			j.t.Error("the job doesn't end")
		}
	})
	return ended
}

// enter connects as a member's ssh does: with the key that Krater was told, to the host key that Krater was told.
func enter(t *testing.T, f *fakeKrater, v shellVisit, key ssh.Signer) (*ssh.Client, error) {
	t.Helper()
	f.mu.Lock()
	said := f.heartbeats[len(f.heartbeats)-1]["shell"].(map[string]any)["host_key"].(string)
	f.mu.Unlock()
	host, _, _, _, err := ssh.ParseAuthorizedKey([]byte(said))
	must(t, err)
	c, channels, requests, err := ssh.NewClientConn(v.conn, "job", &ssh.ClientConfig{User: "krater", Auth: []ssh.AuthMethod{ssh.PublicKeys(key)},
		HostKeyCallback: ssh.FixedHostKey(host), Timeout: 20 * time.Second})
	if err != nil {
		return nil, err
	}
	return ssh.NewClient(c, channels, requests), nil
}

// screen collects what a terminal shows.
type screen struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *screen) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}
func (s *screen) String() string { s.mu.Lock(); defer s.mu.Unlock(); return s.buf.String() }

func (s *screen) shows(t *testing.T, pattern string) {
	t.Helper()
	want := regexp.MustCompile(pattern)
	for end := time.Now().Add(15 * time.Second); !want.MatchString(s.String()); time.Sleep(20 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatalf("the terminal doesn't show %q:\n%s", pattern, s.String())
		}
	}
}

func openScreen(t *testing.T, client *ssh.Client) (*ssh.Session, io.Writer, *screen) {
	t.Helper()
	session, err := client.NewSession()
	must(t, err)
	seen := &screen{}
	session.Stdout, session.Stderr = seen, seen
	in, err := session.StdinPipe()
	must(t, err)
	must(t, session.RequestPty("xterm-256color", 40, 120, ssh.TerminalModes{}))
	must(t, session.Shell())
	return session, in, seen
}

func TestSandboxAShellInARunningJob(t *testing.T) {
	for _, image := range []string{"", "tools"} { // without bash, and with it
		t.Run("image "+image, func(t *testing.T) {
			j, f := shellJob(t, image)
			f.secrets = map[string]string{"HF_TOKEN": "a secret"}
			key, line := memberKey(t)
			f.allow("one", line, nil)
			ended := j.begin(`echo from the job > /krater/outputs/seen; until [ -e /krater/enough ]; do sleep 0.1; done; echo the command ends; exit 4`)
			client, err := enter(t, f, f.visit(t), key)
			must(t, err)
			_, in, seen := openScreen(t, client)
			say := func(text, shows string) { t.Helper(); _, _ = io.WriteString(in, text); seen.shows(t, shows) }
			say("echo \"[$HF_TOKEN]\" $(id -u) $(pwd) $TERM $KRATER_OUTPUT_DIR\n", fmt.Sprintf(`\[a secret\] %d /krater xterm-256color /krater/outputs`, os.Getuid()))
			say("cat /krater/outputs/seen; stty size; tty\n", `from the job\s+40 120\s+/dev/pts/0`)
			say("sleep 100\n", "sleep 100")
			time.Sleep(300 * time.Millisecond)
			say("\x1a", "Stopped")
			say("jobs; kill %1; echo ju''st\n", `(?s)Stopped.*sleep 100.*just`)
			say("sleep 99\n", "sleep 99\r")
			time.Sleep(300 * time.Millisecond)
			say("\x03echo code $?\n", `code 130`)
			// It has the rights of the job's command, and no way to more.
			say("grep -E 'NoNewPrivs|Seccomp:|CapEff|CapPrm' /proc/self/status\n", `(?s)CapPrm:\s+0+\s.*CapEff:\s+0+\s.*NoNewPrivs:\s+1\s.*Seccomp:\s+2`)
			say("su -c id </dev/null 2>&1; id -u; echo tri''ed\n", "tried")
			if regexp.MustCompile(`(?m)^(uid=)?0\b`).MatchString(seen.String()) {
				t.Errorf("someone is root:\n%s", seen.String())
			}
			// What it leaves running doesn't keep the job.
			say("nohup sleep 1000 >/dev/null 2>&1 & (trap '' HUP TERM; sleep 1000) &\necho le''ft\n", "left")
			say("touch /krater/enough\n", "enough")
			if code := <-ended; code != 0 {
				t.Errorf("sif-job ended with %d", code)
			}
			j.wantExit(4)
			if got := f.ended(t, "one"); got["reason"] != shellJobEnded || got["bytes_in"].(float64) == 0 || got["bytes_out"].(float64) == 0 {
				t.Errorf("Krater heard %v", got)
			}
			if log := j.log(); !strings.Contains(log, "the command ends") || strings.Contains(log, "le''ft") || strings.Contains(log, "ticket-one") {
				t.Errorf("the job's log:\n%s", log)
			}
		})
	}
}

func TestSandboxAShellTakesOnlyItsOwnKeyAndGivesNothingElse(t *testing.T) {
	j, f := shellJob(t, "tools")
	key, line := memberKey(t)
	stranger, _ := memberKey(t)
	f.allow("stranger", line, nil)
	ended := j.begin(`until [ -e /krater/enough ]; do sleep 0.1; done`)
	if _, err := enter(t, f, f.visit(t), stranger); err == nil {
		t.Error("another key opened the shell")
	}
	f.ended(t, "stranger")

	f.allow("command", line, nil)
	client, err := enter(t, f, f.visit(t), key)
	must(t, err)
	if _, err := client.Dial("tcp", "127.0.0.1:80"); err == nil || !strings.Contains(err.Error(), "nothing else") {
		t.Errorf("a port was forwarded: %v", err)
	}
	if _, err := client.Listen("tcp", "127.0.0.1:0"); err == nil {
		t.Error("a port was opened for the member")
	}
	// A command without a terminal: its exit code, and bytes that nothing changed.
	session, err := client.NewSession()
	must(t, err)
	if _, err := client.NewSession(); err == nil {
		t.Error("there is a second shell")
	}
	data := bytes.Repeat([]byte("a\r\n\x00\xff"), 20000)
	session.Stdin = bytes.NewReader(data)
	var out bytes.Buffer
	session.Stdout = &out
	err = session.Run("cat; exit 3")
	if exit, ok := err.(*ssh.ExitError); !ok || exit.ExitStatus() != 3 || !bytes.Equal(out.Bytes(), data) {
		t.Errorf("%v, %d bytes of %d", err, out.Len(), len(data))
	}
	client.Close()
	if got := f.ended(t, "command"); got["reason"] != shellLogout {
		t.Errorf("%v", got)
	}

	// An idle one ends by itself, and one that Krater ends is gone at the next heartbeat.
	f.allow("idle", line, map[string]any{"idle_seconds": 3})
	client, err = enter(t, f, f.visit(t), key)
	must(t, err)
	_, in, seen := openScreen(t, client)
	_, _ = io.WriteString(in, "while :; do echo tick; sleep 0.2; done\n") // it says a lot, and nobody types
	seen.shows(t, "nothing was typed")
	if got := f.ended(t, "idle"); got["reason"] != shellIdle {
		t.Errorf("%v", got)
	}
	f.allow("revoked", line, nil)
	v := f.visit(t)
	client, err = enter(t, f, v, key)
	must(t, err)
	_, in, seen = openScreen(t, client)
	_, _ = io.WriteString(in, "echo in''side; sleep 1234\n")
	seen.shows(t, "inside")
	f.mu.Lock()
	f.session = nil
	f.mu.Unlock()
	if got := f.ended(t, "revoked"); got["reason"] != shellRevoked {
		t.Errorf("%v", got)
	}
	gone := make(chan struct{})
	go func() { _ = client.Wait(); close(gone) }()
	select {
	case <-gone:
	case <-time.After(10 * time.Second):
		t.Error("the member is still connected")
	}
	for end := time.Now().Add(5 * time.Second); j.runs("sleep\x001234"); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(end) {
			t.Error("what ran in front of the shell still runs")
			break
		}
	}
	must(t, os.WriteFile(filepath.Join(j.folder, "data", "enough"), nil, 0o600))
	<-ended
	j.wantExit(0)
}

func (j *hostJob) runs(line string) bool {
	pids, _ := j.cg.child("box").pids()
	for _, pid := range pids {
		if data, _ := os.ReadFile(procFile(pid, "cmdline")); strings.HasPrefix(string(data), line) {
			return true
		}
	}
	return false
}

// The member hears that the job is stopped, and an open shell doesn't hold the stop up.
func TestSandboxAStopTellsTheShellAndDoesntWaitForIt(t *testing.T) {
	j, f := shellJob(t, "tools")
	key, line := memberKey(t)
	f.allow("one", line, nil)
	inside := make(chan struct{})
	told := j.stopWhen(func() bool {
		select {
		case <-inside:
			return true
		default:
			return false
		}
	}, 0)
	ended := j.begin(`trap 'echo stopping; exit 0' TERM; while :; do sleep 0.1; done`)
	client, err := enter(t, f, f.visit(t), key)
	must(t, err)
	_, _, seen := openScreen(t, client)
	seen.shows(t, `\$ `)
	close(inside)
	at := <-told
	seen.shows(t, "The job is being stopped")
	if code := <-ended; code != ExitInterrupted || time.Since(at) > 20*time.Second {
		t.Errorf("it ended with %d after %s", code, time.Since(at))
	}
	f.ended(t, "one")
}

// Messages of a socket can carry open files. The runner takes none.
func TestAFileInAMessageDoesntReachTheRunner(t *testing.T) {
	_, h, _, _ := hostShell(t)
	h.detach()
	theirs, ours, err := inputFor(true)
	must(t, err)
	defer theirs.Close()
	h.attach(ours, jobCommand{})
	count := func() int { files, _ := os.ReadDir("/proc/self/fd"); return len(files) }
	before := count()
	for i := range 50 {
		file, err := os.Open("/dev/null")
		must(t, err)
		data := []byte("d\x00\x00\x00\x07\x00\x01x")
		if i == 0 {
			data = []byte("h\x00\x00\x00\x00\x00\x00")
		}
		must(t, syscall.Sendmsg(int(theirs.Fd()), data, syscall.UnixRights(int(file.Fd())), nil, 0))
		file.Close()
	}
	for end := time.Now().Add(5 * time.Second); h.beat()["ready"] != true && time.Now().Before(end); time.Sleep(time.Millisecond) {
	}
	time.Sleep(100 * time.Millisecond)
	if after := count(); after > before || h.beat()["ready"] != true {
		t.Errorf("%d files are open, %d before; ready: %v", after, before, h.beat()["ready"])
	}
}

func TestSandboxNothingGetsOutOfAShell(t *testing.T) {
	out, bad := escapeOutputOf(t, "", "tcp://44.30.0.3:8000", true)
	if bad || failures(out) != "" {
		t.Errorf("found:\n%s", failures(out))
	}
	for _, want := range []string{"open a shell", "the shell has a terminal", "can't become root", "can't mount another devpts", "can't open /dev/tty1",
		"the terminal is the sandbox's", "the attempts in the shell came to their end", "the shell gives no forwarding", "can't open a terminal"} {
		if !strings.Contains(out, "ok   "+want) {
			t.Errorf("it didn't try: %s", want)
		}
	}
	// A program of the image's says nothing about the result, and an image can't break the test either.
	for _, image := range []string{"evil-forge", "evil-shell", "evil-hang"} {
		if out, bad := escapeOutputOf(t, testImage(t, image), "tcp://44.30.0.3:8000", true); bad || strings.Contains(out, "FORGED") {
			t.Errorf("%s:\n%s", image, failures(out))
		}
	}
}

func TestSandboxTerminalsThatArentTheJobsOwnAreRefused(t *testing.T) {
	terminalsOn := func(box *apptainerBox) { box.testShell = true }
	bind := func(args []string) []string { return append(args, "--bind", "/dev/pts:/dev/pts") }
	for name, c := range map[string]struct {
		change func(*apptainerBox)
		says   string
	}{
		"the machine's":      {func(b *apptainerBox) { b.alter, b.alterOrder = bind, func(o *guardOrder) { o.Shell = true } }, "the job could take all of the machine's terminals"},
		"none, with a shell": {func(b *apptainerBox) { b.alterOrder = func(o *guardOrder) { o.Shell = true } }, "no terminals of its own"},
		"without a limit":    {func(b *apptainerBox) { terminalsOn(b); b.manyTerminals = true }, "it could take all of the machine's terminals"},
	} {
		t.Run(name, func(t *testing.T) {
			j := newHostJob(t, newFakeKrater(t))
			box := j.box()
			c.change(box)
			var out bytes.Buffer
			if _, err := box.Start("echo RAN", nil, &out); err == nil || !strings.Contains(err.Error(), c.says) || strings.Contains(out.String(), "RAN") {
				t.Errorf("error %v, output %q; want a refusal that says %q", err, out.String(), c.says)
			}
		})
	}
}

// A runner that Krater offers no shell does all as one from before shells: the same settings of Apptainer, the same words
// to the guard and to Krater, a pipe for the guard's input, and no look at terminals. Old agents start this runner too.
func TestAJobThatCantHaveAShellStartsAsBefore(t *testing.T) {
	box := &apptainerBox{}
	if string(box.conf()) != apptainerConf {
		t.Error("Apptainer's settings changed")
	}
	order, err := json.Marshal(guardOrder{Command: "true", Shell: box.hasTerminals()})
	must(t, err)
	if strings.Contains(string(order), "shell") {
		t.Errorf("the guard hears of a shell: %s", order)
	}
	r, w, err := inputFor(false)
	must(t, err)
	defer r.Close()
	defer w.Close()
	if info, err := r.Stat(); err != nil || info.Mode()&os.ModeNamedPipe == 0 {
		t.Errorf("the guard's input is no pipe: %v, %v", info, err)
	}
	if wrong := checkTerminals(guardOrder{}); wrong != nil {
		t.Errorf("a new reason to refuse a job: %q", wrong)
	}
	f := newFakeKrater(t)
	api := &API{BaseURL: f.server.URL, Token: f.token, HTTP: apiClient()}
	beat := map[string]any{"phase": "running"}
	_, err = api.HeartbeatReply(context.Background(), beat)
	must(t, err)
	if len(beat) != 1 || api.Shell.beatEvery(time.Minute) != time.Minute {
		t.Errorf("the heartbeat changed: %v", beat)
	}
}

func TestTheMachinesOwnTerminalsAreKnownFromOutside(t *testing.T) {
	own, err := os.ReadFile("/proc/self/mountinfo")
	must(t, err)
	if !strings.Contains(string(own), " - devpts ") {
		t.Skip("there are none here")
	}
	if wrong := strings.Join(hostTerminals(string(own), true), "; "); !strings.Contains(wrong, "machine's own") {
		t.Errorf("a sandbox with a shell and the machine's terminals: %q", wrong)
	}
	if wrong := strings.Join(hostTerminals(string(own), false), "; "); !strings.Contains(wrong, "terminals without a shell") {
		t.Errorf("a sandbox without a shell, and with terminals: %q", wrong)
	}
	if wrong := hostTerminals("1 2 9:9 / /dev/pts rw,nosuid,noexec - devpts devpts rw,mode=620,max=128", true); len(wrong) > 0 {
		t.Errorf("one with its own: %q", wrong)
	}
}

// The machine has a few thousand terminals for everybody. A job that takes all it can gets to its own limit, also when it
// closes the end that shows in /dev/pts.
func TestSandboxAJobCantTakeAllOfTheMachinesTerminals(t *testing.T) {
	j := newHostJob(t, newFakeKrater(t))
	box := j.box()
	box.testShell = true
	var out screen
	cmd, err := box.Start(`python3 - <<'P'
import fcntl, os, struct, time
held = []
try:
    while len(held) < 1000:
        main = os.open("/dev/ptmx", os.O_RDWR | os.O_NOCTTY)
        fcntl.ioctl(main, 0x40045431, struct.pack("i", 0))
        held.append(os.open("/dev/pts/%d" % struct.unpack("i", fcntl.ioctl(main, 0x80045430, b"0000"))[0], os.O_RDWR | os.O_NOCTTY))
        os.close(main)
except OSError as e: print("stopped at", len(held), "with", e.errno, "and", len(os.listdir("/dev/pts")), "to see.", flush=True)
time.sleep(1000)
P`, nil, &out)
	must(t, err)
	out.shows(t, fmt.Sprintf("stopped at %d with 28 and 1 to see", maxTerminals)) // ENOSPC
	if f, err := os.OpenFile("/dev/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0); err != nil {
		t.Errorf("the machine has no terminal left: %v", err)
	} else {
		f.Close()
	}
	box.Kill(cmd)
}
