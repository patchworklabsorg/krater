package main

import (
	"errors"
	"io"
	"log"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Sandbox starts the member's command in a container of its own, with the runner outside on the host. Only the way a
// container is started and stopped is behind it; the rest of a job (restores, heartbeats, uploads, the exit report)
// is the same as in a rented container. Apptainer is the only one today (apptainer_linux.go).
type Sandbox interface {
	// Start runs `command` with `sh -c` in the container, with only `env` set, and its output to `out`. It starts
	// nothing, and says why, unless every protection is in place; the error is an errJobFault when the job's own image
	// is the reason. The command's Wait returns when the command ends, not when its output does (pipeOutput): something
	// it left running can keep that open. Kill ends the output too.
	Start(command string, env []string, out io.Writer) (*exec.Cmd, error)
	// Path is where the container sees a folder of the host's job folder.
	Path(host string) string
	// Terminate asks the command to end (SIGTERM). Kill ends everything in the container, and returns when nothing runs.
	Terminate(cmd *exec.Cmd)
	Kill(cmd *exec.Cmd)
}

// StopRequest stops the command from outside the job's own logic (the machine's agent, a limit).
type StopRequest struct {
	Why string
	// The machine is taken back: save the checkpoints and leave, but don't report an exit, so that Krater moves the job.
	Interrupted bool
	// Asked once the command ended, about an Interrupted stop (optional): blank, or why the job itself is at fault. Then
	// its end is reported and it doesn't go on elsewhere.
	Fault func() string
	// The project's shared folder was over its limit. That is no job's fault by itself, but Krater knows how often it
	// ended this job's attempts, and says whether it goes on elsewhere (API.SharedFull). Of an Interrupted stop.
	Shared bool
	// When the machine must be clear: the last uploads end before it. Zero: no such moment.
	By time.Time
	// The job may have its grace (StartInfo.StopGraceSeconds): the agent asked, because Krater did or the partner uses
	// the machine, and By is only the agent's own time for the stop, not a moment the machine must be clear.
	Grace bool
}

// Exit codes of the runner where a machine's agent started it. The agent reads them; Krater never sees them as a
// job's exit code, because the runner reports none in these cases.
const (
	ExitInterrupted = 75 // stopped from outside: the job goes on elsewhere
	ExitUnsafe      = 70 // a protection is missing: nothing ran
	ExitNoRelay     = 69 // the way out to the internet is away: nothing ran, and the machine is fine
	ExitStuck       = 71 // processes of the job don't end: the machine isn't free
	ExitShared      = 72 // the project's shared folder is full or can't be counted: nothing ran. The agent empties it
	ExitImage       = 73 // the image file isn't the one Krater named: nothing ran. The agent gets it again
	ExitMisfit      = 74 // the agent that started it is for another version of this program: nothing ran
	ExitNoInternet  = 76 // of the escape test: all attempts failed, but the internet didn't answer the job
	ExitNotReady    = 77 // of the escape test: it couldn't be prepared, so it says nothing about the sandbox
)

// What Run returns with those codes: a job's command can end with any code itself.
var (
	errInterrupted = errors.New("the job was stopped to go on elsewhere")
	errUnsafe      = errors.New("the sandbox isn't safe to use")
	errJobFault    = errors.New("the job's image can't run here")
	errBadImage    = errors.New("the image file on this machine isn't the one Krater named")
	errTold        = errors.New("Krater knows that the job ended")
)

// startPlain is the command in the runner's own container, in a process group of its own.
func startPlain(command string, env []string) *exec.Cmd {
	cmd := exec.Command("sh", "-c", command)
	cmd.Env = env
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	return cmd
}

// leftRunning says if a process group still has a process that runs, after its first one ended. One that has ended too
// but that nobody waited for doesn't count.
func leftRunning(group int) bool {
	if syscall.Kill(-group, 0) != nil {
		return false
	}
	stats, _ := filepath.Glob("/proc/[0-9]*/stat")
	for _, path := range stats {
		data, _ := os.ReadFile(path)
		f := strings.Fields(string(data[strings.LastIndexByte(string(data), ')')+1:])) // state, parent, group
		if len(f) > 2 && f[2] == strconv.Itoa(group) && f[0] != "Z" {
			return true
		}
	}
	return len(stats) == 0
}

// pipeOutput starts a command that writes to the two writers through pipes of our own: with exec's, Wait would go on
// until everything the command left running has closed them, and nobody could tell when the command itself ended. The
// returned function waits for the rest of the output, but no longer than `limit`.
func pipeOutput(cmd *exec.Cmd, stdout, stderr io.Writer) (drain func(limit time.Duration), err error) {
	var ours, theirs []*os.File
	closeAll := func(files []*os.File) {
		for _, f := range files {
			f.Close()
		}
	}
	for range 2 {
		r, w, err := os.Pipe()
		if err != nil {
			closeAll(append(ours, theirs...))
			return nil, err
		}
		ours, theirs = append(ours, r), append(theirs, w)
	}
	cmd.Stdout, cmd.Stderr = theirs[0], theirs[1]
	err = cmd.Start()
	closeAll(theirs)
	if err != nil {
		closeAll(ours)
		return nil, err
	}
	var copying sync.WaitGroup
	for i, to := range []io.Writer{stdout, stderr} {
		copying.Add(1)
		go func() {
			defer copying.Done()
			_, _ = io.Copy(to, ours[i])
		}()
	}
	return func(limit time.Duration) {
		timer := time.AfterFunc(limit, func() { closeAll(ours) })
		copying.Wait()
		if timer.Stop() {
			closeAll(ours)
		}
	}, nil
}

// The job's log is for its team, and members must not learn where a partner's machine is. So on a host the runner's
// own lines lose addresses, and the query strings of URLs (presigned ones are credentials) everywhere.
var scrubs = []struct {
	re   *regexp.Regexp
	with string
}{
	{regexp.MustCompile(`\?[^\s"']+=[^\s"']*`), "?..."},
	{regexp.MustCompile(`\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b`), "<address>"},
}

// addressLike finds what could be an IPv6 address, with its zone, brackets and port; ParseAddr decides.
var addressLike = regexp.MustCompile(`\[?([0-9A-Za-z.]*:[0-9A-Za-z:.]*(?:%[\w.-]+)?)\]?(:\d+)?`)

func scrub(line string) string {
	line = addressLike.ReplaceAllStringFunc(line, func(found string) string {
		token := addressLike.FindStringSubmatch(found)[1]
		// With what can be around it: "fe80::1: refused", "tcp:fe80::1".
		trimmed := strings.TrimRight(token, ".")
		for _, candidate := range []string{trimmed, strings.TrimSuffix(trimmed, ":"), trimmed[strings.Index(trimmed, ":")+1:]} {
			if addr, err := netip.ParseAddr(candidate); err == nil && addr.Is6() && !addr.IsUnspecified() {
				if strings.HasPrefix(found, "[") {
					return "<address>"
				}
				return strings.Replace(found, candidate, "<address>", 1)
			}
		}
		return found
	})
	for _, s := range scrubs {
		line = s.re.ReplaceAllString(line, s.with)
	}
	return line
}

// scrubWriter scrubs each line the log package writes (one Write per line).
type scrubWriter struct {
	mu sync.Mutex
	w  io.Writer
}

func (s *scrubWriter) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, err := io.WriteString(s.w, oneLogLine(scrub(string(p)))); err != nil {
		return 0, err
	}
	return len(p), nil
}

// oneLogLine keeps text that a job chose from starting a line of its own.
func oneLogLine(line string) string {
	return strings.ReplaceAll(strings.TrimSuffix(line, "\n"), "\n", `\n`) + "\n"
}

// scrubJournal puts a scrubWriter before the log package's output, once.
func scrubJournal() {
	if _, already := log.Writer().(*scrubWriter); !already {
		log.SetOutput(&scrubWriter{w: log.Writer()})
	}
}

// scrubbedError is an error whose text can go to the machine's journal.
type scrubbedError struct{ error }

func (e scrubbedError) Error() string {
	return strings.TrimSuffix(oneLogLine(scrub(e.error.Error())), "\n")
}
func (e scrubbedError) Unwrap() error { return e.error }
