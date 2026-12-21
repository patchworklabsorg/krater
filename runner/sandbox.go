package main

import (
	"errors"
	"io"
	"os/exec"
	"regexp"
	"sync"
	"syscall"
)

// Sandbox starts the member's command in a container of its own, with the runner outside on the host. Only the way a
// container is started and stopped is behind it; the rest of a job (restores, heartbeats, uploads, the exit report)
// is the same as in a rented container.
type Sandbox interface {
	// Start runs `command` with `sh -c` in the container, with only `env` set, and its output to `out`. It starts
	// nothing, and says why, unless every protection is in place.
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
}

// Exit codes of the runner where a machine's agent started it. The agent reads them; Krater never sees them as a
// job's exit code, because the runner reports none in these cases.
const (
	ExitInterrupted = 75 // stopped from outside: the job goes on elsewhere
	ExitUnsafe      = 70 // a protection is missing: nothing ran
)

// What Run returns with those codes: a job's command can end with any code itself.
var (
	errInterrupted = errors.New("the job was stopped to go on elsewhere")
	errUnsafe      = errors.New("the sandbox isn't safe to use")
)

// startPlain runs the command in the runner's own container, in a process group of its own.
func startPlain(command string, env []string, stdout, stderr io.Writer) *exec.Cmd {
	cmd := exec.Command("sh", "-c", command)
	cmd.Env, cmd.Stdout, cmd.Stderr = env, stdout, stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	return cmd
}

// The job's log is for its team, and members must not learn where a partner's machine is. So on a host the runner's
// own lines lose addresses, and the query strings of URLs (presigned ones are credentials) everywhere.
var scrubs = []struct {
	re   *regexp.Regexp
	with string
}{
	{regexp.MustCompile(`\?[^\s"']+=[^\s"']*`), "?..."},
	{regexp.MustCompile(`\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b`), "<address>"},
	{regexp.MustCompile(`(?i)\[?\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){3,7}(%\w+)?\]?(:\d+)?`), "<address>"},
}

func scrub(line string) string {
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
	if _, err := io.WriteString(s.w, scrub(string(p))); err != nil {
		return 0, err
	}
	return len(p), nil
}
