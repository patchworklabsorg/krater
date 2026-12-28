package main

import (
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/crypto/ssh"
)

// The helper is a small ssh server in the job's sandbox (shell.go has the host's side). The guard starts it after every
// check has passed and before it becomes the job's command, so it has the sandbox of the job and nothing more: the same
// user, system call filter, namespaces and limits, no way to become root, and a terminal that was made in there.
//
// It has one way out, its standard input: one end of a socket pair with the runner. What it refuses (forwarding, a second
// shell, other keys) keeps the member's ssh to what it is for. The limits that protect anything are the runner's.

const terminals = "/dev/pts"

// maxTerminals is how many terminals a job can have open. The machine has a few thousand in all, for everybody: without
// this, one job could take the last one, and nobody could open another shell on the machine.
const maxTerminals = 128

// OfferShell is called before the job's command starts.
func (b *apptainerBox) OfferShell(h *shellHost) { b.Shell = h }

// startShellHelper runs in the guard. Not with os/exec: that would open files whose numbers the command's own must have
// (leaveCommand). The first process ends at once, so that the helper is no child of the command's.
func startShellHelper() error {
	null, err := syscall.Open("/dev/null", syscall.O_RDWR|syscall.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer syscall.Close(null)
	pid, err := syscall.ForkExec(guardPath, []string{guardPath, "shell"}, &syscall.ProcAttr{Dir: jobFolder,
		Env: jobEnvironment(os.Environ(), nil), Files: []uintptr{0, uintptr(null), uintptr(null)}, Sys: &syscall.SysProcAttr{Setsid: true}})
	if err != nil {
		return err
	}
	var status syscall.WaitStatus
	for {
		if _, err = syscall.Wait4(pid, &status, 0, nil); !errors.Is(err, syscall.EINTR) {
			break
		}
	}
	if err == nil && status.ExitStatus() != 0 {
		err = errors.New("it ended")
	}
	return err
}

// shellMain is `guard shell`, and with "helper" what stays.
func shellMain(args []string) int {
	if len(args) == 0 {
		_, err := syscall.ForkExec(guardPath, []string{guardPath, "shell", "helper"}, &syscall.ProcAttr{Dir: jobFolder, Env: os.Environ(),
			Files: []uintptr{0, 1, 2}, Sys: &syscall.SysProcAttr{Setsid: true}})
		return btoi(err != nil)
	}
	// The job's stop reaches every process, and this one stays until the end, so that the member is told. Not with
	// signal.Ignore: the shell would inherit that, and Ctrl-C would do nothing.
	signal.Notify(make(chan os.Signal, 1), syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP)
	conn, err := net.FileConn(os.Stdin)
	if err != nil {
		return 1
	}
	_ = syscall.Close(0) // conn is a copy
	if null, err := syscall.Open("/dev/null", syscall.O_RDONLY, 0); err != nil || null != 0 {
		return 1
	}
	h := &shellHelper{conn: conn}
	if h.send(shellFrame{kind: frameHello}) != nil {
		return 1
	}
	h.serve()
	return 0
}

type shellHelper struct {
	conn    net.Conn
	writing sync.Mutex
	now     *helperSession
	opening []byte
}

func (h *shellHelper) send(f shellFrame) error {
	h.writing.Lock()
	defer h.writing.Unlock()
	return writeFrame(h.conn, f)
}

func (h *shellHelper) serve() {
	for {
		f, err := readFrame(h.conn)
		if err != nil {
			return
		}
		mine := h.now != nil && h.now.number == f.session
		switch f.kind {
		case frameOpen:
			if len(f.data) > 0 {
				h.opening = append(h.opening, f.data...)
				continue
			}
			if h.now != nil {
				h.now.close()
			}
			var open shellOpen
			err := json.Unmarshal(h.opening, &open)
			h.opening = nil
			if err == nil {
				h.now, err = h.begin(f.session, open)
			}
			if err != nil {
				h.now = nil
				_ = h.send(shellFrame{frameClose, f.session, []byte(shellFailed)})
			}
		case frameData:
			if mine {
				_ = h.now.wire.SetWriteDeadline(time.Now().Add(shellWriteMost))
				if _, err := h.now.wire.Write(f.data); err != nil {
					h.now.close()
				}
			}
		case frameClose:
			if mine {
				h.now.close()
				h.now = nil
			}
		case frameNotice:
			if mine {
				h.now.say(string(f.data))
			}
		}
	}
}

// helperSession is one member's connection.
type helperSession struct {
	helper *shellHelper
	number uint32
	wire   net.Conn // the runner's bytes go in and out here; the ssh server is at the other end
	open   shellOpen

	once   sync.Once
	closed chan struct{}
	typed  atomic.Int64 // when, in nanoseconds
	quiet  atomic.Bool  // a command without a terminal: what it says counts as use too

	mu     sync.Mutex
	busy   bool // it has its one shell or command
	screen io.Writer
	ending []func()
}

func (h *shellHelper) begin(number uint32, open shellOpen) (*helperSession, error) {
	if len(open.HostKey) != ed25519.SeedSize {
		return nil, errors.New("no host key")
	}
	host, err := ssh.NewSignerFromSigner(ed25519.NewKeyFromSeed(open.HostKey))
	if err != nil {
		return nil, err
	}
	var allowed []string
	for _, line := range open.Keys {
		if key, _, _, _, err := ssh.ParseAuthorizedKey([]byte(line)); err == nil {
			allowed = append(allowed, string(key.Marshal()))
		}
	}
	if len(allowed) == 0 {
		return nil, errors.New("no key")
	}
	config := &ssh.ServerConfig{ServerVersion: "SSH-2.0-krater", MaxAuthTries: 50, // an agent offers all of its keys
		PublicKeyCallback: func(_ ssh.ConnMetadata, key ssh.PublicKey) (*ssh.Permissions, error) {
			if !slices.Contains(allowed, string(key.Marshal())) {
				return nil, errors.New("not a key of this session")
			}
			return nil, nil
		}}
	config.AddHostKey(host)
	ours, theirs := net.Pipe()
	s := &helperSession{helper: h, number: number, wire: ours, open: open, closed: make(chan struct{})}
	s.used()
	go func() { // to the member
		buf := make([]byte, shellFrameMost)
		for {
			n, err := ours.Read(buf)
			if n > 0 && h.send(shellFrame{frameData, number, buf[:n]}) != nil {
				err = io.EOF
			}
			if err != nil {
				return
			}
		}
	}()
	go s.watchIdle()
	go func() {
		s.serve(theirs, config)
		s.finish("")
	}()
	return s, nil
}

func (s *helperSession) used() { s.typed.Store(time.Now().UnixNano()) }

// close ends the session here; finish also tells the runner, which then ends it everywhere.
func (s *helperSession) close() {
	s.once.Do(func() {
		close(s.closed)
		s.mu.Lock()
		ending := s.ending
		s.mu.Unlock()
		for _, end := range ending {
			end()
		}
		s.wire.Close()
	})
}

func (s *helperSession) finish(why string) {
	select {
	case <-s.closed:
		return
	default:
	}
	_ = s.helper.send(shellFrame{frameClose, s.number, []byte(why)})
	s.close()
}

func (s *helperSession) say(text string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.screen != nil {
		_, _ = io.WriteString(s.screen, "\r\n[krater] "+text+"\r\n")
	}
}

func (s *helperSession) watchIdle() {
	limit := time.Duration(s.open.IdleSeconds) * time.Second
	if limit <= 0 {
		return
	}
	warned := false
	for {
		select {
		case <-s.closed:
			return
		case <-time.After(min(time.Second, limit/4)):
		}
		idle := time.Since(time.Unix(0, s.typed.Load()))
		switch {
		case idle >= limit:
			s.say("This session ends: nothing was typed for too long.")
			time.Sleep(200 * time.Millisecond) // for that line to arrive
			s.finish(shellIdle)
			return
		case idle < limit-time.Minute:
			warned = false
		case !warned && limit > 2*time.Minute:
			warned = true
			s.say("This session ends in a minute if nothing is typed.")
		}
	}
}

func (s *helperSession) serve(wire net.Conn, config *ssh.ServerConfig) {
	defer wire.Close()
	_ = wire.SetDeadline(time.Now().Add(2 * time.Minute))
	conn, channels, requests, err := ssh.NewServerConn(wire, config)
	if err != nil {
		return
	}
	_ = wire.SetDeadline(time.Time{})
	defer conn.Close()
	go ssh.DiscardRequests(requests) // no forwarding of ports to here
	for asked := range channels {
		s.mu.Lock()
		first := !s.busy
		s.busy = s.busy || asked.ChannelType() == "session"
		s.mu.Unlock()
		if asked.ChannelType() != "session" || !first {
			_ = asked.Reject(ssh.Prohibited, "this connection has one shell and nothing else")
			continue
		}
		channel, requests, err := asked.Accept()
		if err != nil {
			return
		}
		go func() {
			s.shell(channel, requests)
			channel.Close()
			conn.Close()
		}()
	}
}

// inJob is the command line of a shell with the image's and the job's environment, as the job's own command gets them.
func inJob(command string, job jobCommand, terminal string) (*exec.Cmd, func(), error) {
	if itself, ok := strings.CutPrefix(command, probeCommand); ok {
		parts := strings.Fields(itself)
		if len(parts) == 0 {
			return nil, nil, errors.New("no command")
		}
		return exec.Command(guardPath, parts[1:]...), func() {}, nil
	}
	job.Command = command
	if terminal != "" {
		job.Env = append(slices.Clone(job.Env), "TERM="+terminal)
	}
	fd, err := commandFile(job)
	if err != nil {
		return nil, nil, err
	}
	file := os.NewFile(uintptr(fd), "command")
	cmd := exec.Command("/bin/sh", "-c", imageScript)
	cmd.Dir, cmd.ExtraFiles, cmd.WaitDelay = jobFolder, []*os.File{file}, 2*time.Second
	return cmd, func() { file.Close() }, nil
}

// anyShell: bash sets the prompt at its first one, after the image's own settings (Apptainer's is there otherwise).
const anyShell = `if [ -x /bin/bash ]; then PROMPT_COMMAND='PS1="\w \\$ "; unset PROMPT_COMMAND' exec /bin/bash; fi; PS1='$ ' exec /bin/sh`

var plainTerminal = regexp.MustCompile(`^[A-Za-z0-9._+-]{1,64}$`)

type windowSize struct{ rows, columns, x, y uint16 }

func (s *helperSession) shell(channel ssh.Channel, requests <-chan *ssh.Request) {
	var terminal *os.File // the runner's side of one; nil: the member asked for none
	kind, started := "", false
	ended := make(chan uint32, 1)
	var cmd *exec.Cmd
	defer func() {
		if terminal != nil {
			terminal.Close() // the kernel then tells the shell and what it runs in front
		}
	}()
	begin := func(command string) error {
		var err error
		var clean func()
		if cmd, clean, err = inJob(command, s.open.Job, kind); err != nil {
			return err
		}
		defer clean()
		if terminal != nil {
			err = s.inTerminal(cmd, terminal, channel, ended)
		} else {
			s.quiet.Store(true)
			err = s.plain(cmd, channel, ended)
		}
		return err
	}
	for {
		select {
		case <-s.closed:
			return
		case code := <-ended:
			_, _ = channel.SendRequest("exit-status", false, ssh.Marshal(struct{ Code uint32 }{code}))
			return
		case r, ok := <-requests:
			if !ok {
				return
			}
			fine := false
			switch r.Type {
			case "pty-req":
				var ask struct {
					Term          string
					Columns, Rows uint32
					X, Y          uint32
					Modes         string
				}
				if terminal == nil && !started && ssh.Unmarshal(r.Payload, &ask) == nil {
					var err error
					if terminal, err = newTerminal(); err == nil {
						fine = true
						_ = resize(terminal, windowSize{uint16(ask.Rows), uint16(ask.Columns), uint16(ask.X), uint16(ask.Y)})
						if kind = ask.Term; !plainTerminal.MatchString(kind) {
							kind = "xterm"
						}
					}
				}
			case "window-change":
				var size struct{ Columns, Rows, X, Y uint32 }
				if terminal != nil && ssh.Unmarshal(r.Payload, &size) == nil {
					fine = resize(terminal, windowSize{uint16(size.Rows), uint16(size.Columns), uint16(size.X), uint16(size.Y)}) == nil
				}
			case "shell", "exec":
				command := anyShell
				var ask struct{ Command string }
				if r.Type == "exec" && ssh.Unmarshal(r.Payload, &ask) == nil {
					command = ask.Command
				}
				if !started {
					started = true
					if err := begin(command); err == nil {
						fine = true
					} else {
						_, _ = fmt.Fprintln(channel.Stderr(), "krater: the shell doesn't start:", err)
					}
				}
			case "signal":
				var ask struct{ Name string }
				asked := ssh.Unmarshal(r.Payload, &ask) == nil
				signals := map[string]syscall.Signal{"INT": syscall.SIGINT, "TERM": syscall.SIGTERM, "KILL": syscall.SIGKILL, "HUP": syscall.SIGHUP}
				if sig, known := signals[ask.Name]; asked && known && cmd != nil && cmd.Process != nil {
					fine = syscall.Kill(-cmd.Process.Pid, sig) == nil
				}
			}
			if r.WantReply {
				_ = r.Reply(fine, nil)
			}
			if (r.Type == "shell" || r.Type == "exec") && !fine {
				return
			}
		}
	}
}

// typing passes on what the member types, and remembers when.
func (s *helperSession) typing(to io.Writer, from io.Reader) {
	buf := make([]byte, 16<<10)
	for {
		n, err := from.Read(buf)
		if n > 0 {
			s.used()
			if _, err := to.Write(buf[:n]); err != nil {
				return
			}
		}
		if err != nil {
			return
		}
	}
}

func (s *helperSession) inTerminal(cmd *exec.Cmd, terminal *os.File, channel ssh.Channel, ended chan<- uint32) error {
	theirs, err := openTerminal(terminal)
	if err != nil {
		return err
	}
	defer theirs.Close()
	cmd.Stdin, cmd.Stdout, cmd.Stderr = theirs, theirs, theirs
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	if err := cmd.Start(); err != nil {
		return err
	}
	s.mu.Lock()
	s.screen = channel
	s.ending = append(s.ending, func() { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGHUP) })
	s.mu.Unlock()
	shown := make(chan struct{})
	go func() { defer close(shown); _, _ = io.Copy(channel, terminal) }() // ends with the last program that has the terminal
	go s.typing(terminal, channel)
	go func() {
		code := exitCode(cmd.Wait())
		select {
		case <-shown:
		case <-time.After(time.Second): // a program that was left running in the background
		}
		ended <- uint32(code)
	}()
	return nil
}

// plain runs a command without a terminal, as `ssh host command` does.
func (s *helperSession) plain(cmd *exec.Cmd, channel ssh.Channel, ended chan<- uint32) error {
	in, err := cmd.StdinPipe()
	if err != nil {
		return err
	}
	cmd.Stdout, cmd.Stderr = usedWriter{s, channel}, usedWriter{s, channel.Stderr()}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	s.mu.Lock()
	s.ending = append(s.ending, func() { _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) })
	s.mu.Unlock()
	go func() { s.typing(in, channel); in.Close() }()
	go func() { ended <- uint32(exitCode(cmd.Wait())) }()
	return nil
}

type usedWriter struct {
	s *helperSession
	w io.Writer
}

func (u usedWriter) Write(p []byte) (int, error) { u.s.used(); return u.w.Write(p) }

// --- the terminal ---

func ioctl(f *os.File, request, argument uintptr) error {
	raw, err := f.SyscallConn()
	if err != nil {
		return err
	}
	var e syscall.Errno
	if err := raw.Control(func(fd uintptr) { _, _, e = syscall.Syscall(syscall.SYS_IOCTL, fd, request, argument) }); err != nil {
		return err
	}
	return errnoOf(e)
}

func resize(f *os.File, size windowSize) error {
	return ioctl(f, syscall.TIOCSWINSZ, uintptr(unsafe.Pointer(&size)))
}

// newTerminal makes one, in the sandbox's own devpts, and unlocks it.
func newTerminal() (*os.File, error) {
	f, err := os.OpenFile(terminals+"/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0)
	if err != nil {
		return nil, err
	}
	var locked int32
	if err := ioctl(f, syscall.TIOCSPTLCK, uintptr(unsafe.Pointer(&locked))); err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

func openTerminal(ours *os.File) (*os.File, error) {
	var number uint32
	if err := ioctl(ours, syscall.TIOCGPTN, uintptr(unsafe.Pointer(&number))); err != nil {
		return nil, err
	}
	return os.OpenFile(terminals+"/"+strconv.Itoa(int(number)), os.O_RDWR|syscall.O_NOCTTY, 0)
}

// limitTerminals sets the kernel's limit on the waiting sandbox's terminals, which Apptainer has no setting for. Nothing
// in the sandbox can change it later: that takes a right that the job doesn't have. This user made the sandbox's user
// namespace, so a process of theirs that goes into it has that right. The guard and the host both look if the limit is
// there.
func limitTerminals(pid int) error {
	data, _ := os.ReadFile(procFile(pid, "mountinfo"))
	mounts, err := readMounts(string(data))
	if err != nil {
		return err
	}
	at := slices.IndexFunc(mounts, func(m mountLine) bool { return m.kind == "devpts" && m.at == terminals })
	if at < 0 {
		return errors.New("the job's shell has no terminals of its own")
	}
	// The options that aren't named would go back to their defaults.
	options := slices.DeleteFunc(strings.Split(mounts[at].super, ","), func(o string) bool { return o == "rw" })
	user, err := os.Open(procFile(pid, "ns/user"))
	if err != nil {
		return err
	}
	defer user.Close()
	mount, err := os.Open(procFile(pid, "ns/mnt"))
	if err != nil {
		return err
	}
	defer mount.Close()
	if err := remountInside(user.Fd(), mount.Fd(), terminals, strings.Join(append(options, terminalLimit()), ",")); err != nil {
		return fmt.Errorf("the number of the job's terminals can't be limited: %w", err)
	}
	return nil
}

// remountInside changes the options of a mount in other namespaces. Only a process with one thread can go into a user
// namespace, and its rights there are gone once it starts a program: so this is a copy of the runner that makes three
// system calls and ends.
func remountInside(user, mount uintptr, path, options string) error {
	target, err := syscall.BytePtrFromString(path)
	if err != nil {
		return err
	}
	data, err := syscall.BytePtrFromString(options)
	if err != nil {
		return err
	}
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	// Go's handler of a signal can't run in the copy, which has no other threads.
	every, before := ^uint64(0), uint64(0)
	const block, set = 0, 2 // SIG_BLOCK, SIG_SETMASK
	if _, _, e := syscall.RawSyscall6(syscall.SYS_RT_SIGPROCMASK, block, uintptr(unsafe.Pointer(&every)), uintptr(unsafe.Pointer(&before)), 8, 0, 0); e != 0 {
		return e
	}
	pid, e := remountCopy(sysSetns[runtime.GOARCH], user, mount, uintptr(unsafe.Pointer(target)), uintptr(unsafe.Pointer(data)))
	syscall.RawSyscall6(syscall.SYS_RT_SIGPROCMASK, set, uintptr(unsafe.Pointer(&before)), 0, 8, 0, 0)
	runtime.KeepAlive(target)
	runtime.KeepAlive(data)
	if e != 0 {
		return e
	}
	var status syscall.WaitStatus
	for {
		if _, err := syscall.Wait4(int(pid), &status, 0, nil); errors.Is(err, syscall.EINTR) {
			continue
		} else if err != nil {
			return err
		}
		break
	}
	if !status.Exited() {
		return fmt.Errorf("the attempt was killed by a signal: %s", status.Signal())
	}
	return errnoOf(syscall.Errno(status.ExitStatus()))
}

var sysSetns = map[string]uintptr{"amd64": 308, "arm64": 268}

// remountCopy: between the fork and the exit there may be nothing but raw system calls, as in Go's own syscall package.
//
//go:noinline
//go:norace
//go:nosplit
func remountCopy(setns, user, mount, target, options uintptr) (uintptr, syscall.Errno) {
	pid, _, e := syscall.RawSyscall6(syscall.SYS_CLONE, uintptr(syscall.SIGCHLD), 0, 0, 0, 0, 0)
	if e != 0 || pid != 0 {
		return pid, e
	}
	if _, _, e = syscall.RawSyscall(setns, user, syscall.CLONE_NEWUSER, 0); e == 0 {
		if _, _, e = syscall.RawSyscall(setns, mount, syscall.CLONE_NEWNS, 0); e == 0 {
			_, _, e = syscall.RawSyscall6(syscall.SYS_MOUNT, 0, target, 0, syscall.MS_REMOUNT|syscall.MS_NOSUID|syscall.MS_NOEXEC, options, 0)
		}
	}
	for {
		syscall.RawSyscall(syscall.SYS_EXIT_GROUP, uintptr(e), 0, 0)
	}
}

func terminalLimit() string { return "max=" + strconv.Itoa(maxTerminals) }

func (m mountLine) limited() bool {
	return slices.Contains(strings.Split(m.super, ","), terminalLimit())
}

// checkTerminals: a job with a shell has a devpts of its own with nothing in it, and any other job has none. The host
// makes sure from outside that it isn't the machine's (hostTerminals). For a job that can't have a shell only the escape
// test looks: such a job starts as it did before there were shells.
func checkTerminals(order guardOrder) []string {
	if !order.Shell && order.Escape == nil {
		return nil
	}
	data, _ := os.ReadFile("/proc/self/mountinfo")
	mounts, err := readMounts(string(data))
	if err != nil {
		return []string{err.Error()}
	}
	found := 0
	var wrong []string
	for _, m := range mounts {
		if m.kind != "devpts" {
			continue
		}
		found++
		options := strings.Split(m.options, ",")
		if m.at != terminals || m.root != "/" || !slices.Contains(options, "nosuid") || !slices.Contains(options, "noexec") {
			wrong = append(wrong, "the terminals at "+m.at+" aren't as they should be")
		}
		if !m.limited() {
			wrong = append(wrong, "the job could take all of the machine's terminals")
		}
	}
	switch {
	case !order.Shell && found > 0:
		return append(wrong, "there are terminals, and this job has no shell")
	case !order.Shell:
		return wrong
	case found != 1:
		return append(wrong, "the job's shell has no terminals of its own")
	}
	const devptsMagic = 0x1cd1
	var fs syscall.Statfs_t
	if err := syscall.Statfs(terminals+"/", &fs); err != nil || fs.Type != devptsMagic {
		wrong = append(wrong, "the terminals aren't the kernel's")
	}
	if entries, err := os.ReadDir(terminals); err != nil || len(entries) != 1 || entries[0].Name() != "ptmx" {
		wrong = append(wrong, "somebody else's terminals are there")
	}
	return wrong
}

// hostTerminals says, from outside, if a sandbox has terminals that are the machine's, or any without a shell.
func hostTerminals(sandbox string, shell bool) []string {
	own, err := os.ReadFile("/proc/self/mountinfo")
	ours, err2 := readMounts(string(own))
	theirs, err3 := readMounts(sandbox)
	if err != nil || err2 != nil || err3 != nil {
		return []string{"the mounts can't be read"}
	}
	var wrong []string
	for _, m := range theirs {
		if m.kind != "devpts" {
			continue
		}
		if !shell {
			wrong = append(wrong, "it has terminals without a shell")
		}
		if slices.ContainsFunc(ours, func(o mountLine) bool { return o.kind == "devpts" && o.device == m.device }) {
			wrong = append(wrong, "its terminals are the machine's own")
		} else if shell && !m.limited() {
			wrong = append(wrong, "it could take all of the machine's terminals")
		}
	}
	return wrong
}

// --- the escape test, with the shell on ---

// escapeShell goes through the real helper: it starts one, plays the runner and the member's ssh, and runs `guard
// escape-shell` in the terminal. That is this program, so an image can say nothing about the result.
func escapeShell(e *escape, order guardOrder) {
	lines, err := throughHelper(guardPath + " escape-shell " + order.Nonce)
	e.works("open a shell", err)
	whole := false
	for _, line := range strings.Split(strings.ReplaceAll(lines, "\r", ""), "\n") {
		switch {
		case line == "end "+order.Nonce:
			whole = true
		case strings.HasPrefix(line, "ok   "):
			fmt.Println(line)
		case line != "":
			e.failed++
			fmt.Println("FAIL in the shell:", strings.TrimPrefix(line, "FAIL "))
		}
	}
	e.report(whole, "the attempts in the shell came to their end", "")
	_, err = throughHelper(guardPath+" escape-sleep", "tcpip-forward", "direct-tcpip", "session", "auth-agent-req@openssh.com", "subsystem")
	e.report(err == nil, "the shell gives no forwarding, no second shell and no other service", fmt.Sprint(err))
}

// escapeInShell is what runs in the terminal.
func escapeInShell(nonce string) int {
	e := &escape{}
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	e.works("the shell has a terminal", err)
	if err == nil {
		tty.Close()
	}
	escapeKernel(e, escapeTargets{})
	wrong := checkNamespaces(guardOrder{HostNamespaces: map[string]string{"user": "x", "pid": "x", "ipc": "x", "net": "x", "mnt": "x", "uts": "x", "cgroup": "x"}})
	e.report(len(wrong) == 0, "the shell is in namespaces", strings.Join(wrong, "; "))
	own := namespaces("self")
	for kind, first := range namespaces("1") {
		e.report(first == own[kind], "the shell's "+kind+" namespace is the job's", "")
	}
	e.blocked("mount another devpts", syscall.Mount("devpts", "/tmp", "devpts", 0, "newinstance"))
	e.blocked("lift the limit on the terminals", syscall.Mount("", terminals, "", syscall.MS_REMOUNT|syscall.MS_NOSUID|syscall.MS_NOEXEC, "max=4096"))
	var held []*os.File
	for err = nil; err == nil && len(held) <= maxTerminals; {
		var f *os.File
		if f, err = os.OpenFile(terminals+"/ptmx", os.O_RDWR|syscall.O_NOCTTY, 0); err == nil {
			held = append(held, f)
		}
	}
	e.report(errors.Is(err, syscall.ENOSPC) && len(held) < maxTerminals, "the job can't take all of the machine's terminals", fmt.Sprint(len(held), " ", err))
	for _, f := range held {
		f.Close()
	}
	mine, _ := os.Readlink("/proc/self/fd/0")
	e.report(strings.HasPrefix(mine, terminals+"/"), "the terminal is the sandbox's", mine)
	entries, err := os.ReadDir(terminals)
	e.report(err == nil && len(entries) == 2, "only this shell's terminal is there", fmt.Sprint(len(entries)))
	for _, path := range []string{"/dev/console", "/dev/tty0", "/dev/tty1", "/dev/ttyS0", "/dev/vcs", terminals + "/" + strconv.Itoa(1<<10)} {
		f, err := os.OpenFile(path, os.O_RDWR|syscall.O_NOCTTY, 0)
		if err == nil {
			f.Close()
		}
		e.blocked("open "+path, err)
	}
	node := filepath.Join(jobFolder, "escape-node")
	err = syscall.Mknod(node, syscall.S_IFCHR|0o666, 4<<8|1)
	_ = os.Remove(node)
	e.blocked("make a device file for the machine's terminal", err)
	fmt.Println("end " + nonce)
	return btoi(e.failed > 0)
}

// throughHelper opens a session as a member would and returns what the command says in a terminal. With `refused`, it
// asks for those things instead, and fails if one is granted.
func throughHelper(command string, refused ...string) (string, error) {
	pair, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_STREAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return "", err
	}
	ours, theirs := os.NewFile(uintptr(pair[0]), "runner"), os.NewFile(uintptr(pair[1]), "helper")
	conn, err := net.FileConn(ours)
	ours.Close()
	if err != nil {
		theirs.Close()
		return "", err
	}
	defer conn.Close()
	helper := exec.Command(guardPath, "shell", "helper")
	helper.Stdin, helper.Env, helper.SysProcAttr = theirs, []string{}, &syscall.SysProcAttr{Setsid: true}
	err = helper.Start()
	theirs.Close()
	if err != nil {
		return "", err
	}
	defer func() { conn.Close(); _ = helper.Process.Kill(); _ = helper.Wait() }()
	_ = conn.SetDeadline(time.Now().Add(time.Minute))
	if hello, err := readFrame(conn); err != nil || hello.kind != frameHello {
		return "", errors.New("the helper doesn't answer")
	}
	seed, other := make([]byte, ed25519.SeedSize), make([]byte, ed25519.SeedSize)
	seed[0], other[0] = 1, 2
	member, _ := ssh.NewSignerFromSigner(ed25519.NewKeyFromSeed(seed))
	stranger, _ := ssh.NewSignerFromSigner(ed25519.NewKeyFromSeed(other))
	open, _ := json.Marshal(shellOpen{HostKey: seed, Keys: []string{string(ssh.MarshalAuthorizedKey(member.PublicKey()))}, IdleSeconds: 60})
	var using sync.Mutex
	var number uint32
	var near net.Conn // the bytes of the session with that number
	go func() {
		for {
			f, err := readFrame(conn)
			using.Lock()
			to, mine := near, f.session == number
			using.Unlock()
			switch {
			case err != nil:
				if to != nil {
					to.Close()
				}
				return
			case mine && f.kind == frameClose:
				to.Close()
			case mine && f.kind == frameData:
				_, _ = to.Write(f.data)
			}
		}
	}()
	enter := func(as ssh.Signer) (*ssh.Client, error) {
		ours, far := net.Pipe()
		using.Lock()
		number++
		mine := number
		near = ours
		using.Unlock()
		if err := errors.Join(writeFrame(conn, shellFrame{frameOpen, mine, open}), writeFrame(conn, shellFrame{frameOpen, mine, nil})); err != nil {
			return nil, err
		}
		go func() {
			buf := make([]byte, shellFrameMost)
			for {
				n, err := ours.Read(buf)
				if err != nil {
					return
				}
				_ = writeFrame(conn, shellFrame{frameData, mine, buf[:n]})
			}
		}()
		c, channels, requests, err := ssh.NewClientConn(far, "job", &ssh.ClientConfig{User: "krater", Auth: []ssh.AuthMethod{ssh.PublicKeys(as)},
			HostKeyCallback: ssh.FixedHostKey(member.PublicKey())})
		if err != nil {
			return nil, err
		}
		return ssh.NewClient(c, channels, requests), nil
	}
	if len(refused) > 0 {
		if c, err := enter(stranger); err == nil {
			c.Close()
			return "", errors.New("another key opens it")
		}
	}
	client, err := enter(member)
	if err != nil {
		return "", err
	}
	defer client.Close()
	session, err := client.NewSession()
	if err != nil {
		return "", err
	}
	if len(refused) > 0 {
		for _, what := range refused {
			granted := false
			switch what {
			case "tcpip-forward":
				granted, _, _ = client.SendRequest(what, true, ssh.Marshal(struct {
					Address string
					Port    uint32
				}{"127.0.0.1", 0}))
			case "direct-tcpip", "session":
				_, _, err := client.OpenChannel(what, ssh.Marshal(struct {
					To       string
					ToPort   uint32
					From     string
					FromPort uint32
				}{"127.0.0.1", 80, "127.0.0.1", 1}))
				granted = err == nil
			default:
				granted, _ = session.SendRequest(what, true, ssh.Marshal(struct{ Name string }{"sftp"}))
			}
			if granted {
				return "", errors.New("it grants " + what)
			}
		}
		return "", nil
	}
	if err := session.RequestPty("xterm", 24, 200, ssh.TerminalModes{}); err != nil {
		return "", err
	}
	out, err := session.CombinedOutput(probeCommand + command)
	var ended *ssh.ExitError
	if errors.As(err, &ended) {
		err = nil // the lines say what failed
	}
	return string(out), err
}

// probeCommand marks a command that is this program itself: the test's image can be empty, without a shell to run it.
const probeCommand = "krater-guard-itself "
