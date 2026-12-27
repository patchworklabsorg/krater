package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// These tests start real sandboxes. They need a machine set up as docs/compute/runner.md "Testing the sandbox" says,
// and run only with KRATER_TEST_SIF set to a SIF file with Python. The test program stands in for the runner's: it is
// what the runner starts on the host and binds as the guard.

func TestMain(m *testing.M) {
	if len(os.Args) > 1 && slices.Contains([]string{"sif-job", "net-stage", "guard", "command", "keeper", "shell", "escape-shell", "sandbox-check", "hog", "escape-sleep", "agent"}, os.Args[1]) {
		os.Exit(hostCommand(os.Args[1], os.Args[2:]))
	}
	if len(os.Args) > 1 && os.Args[1] == "test-service" { // a service that starts, and starts one process in a new cgroup
		service, err := delegatedCgroup()
		if err == nil {
			cmd := exec.Command("/bin/true")
			cmd.SysProcAttr = &syscall.SysProcAttr{}
			var dir *os.File
			if err = os.Mkdir(string(service.child("job")), 0o755); err == nil {
				dir, err = service.child("job").into(cmd.SysProcAttr)
			}
			if err == nil {
				err = cmd.Run()
				dir.Close()
			}
		}
		if err != nil {
			fmt.Println(err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	if len(os.Args) > 1 && os.Args[1] == "test-rules" { // loads a script and checks it as the plan's
		var plan netPlan
		var script string
		if err := json.NewDecoder(os.Stdin).Decode(&[]any{&plan, &script}); err != nil {
			panic(err)
		}
		if err := errors.Join(tool(script, nftPath, "-f", "-"), checkRules(plan)); err != nil {
			fmt.Println(err)
			os.Exit(1)
		}
		os.Exit(0)
	}
	if len(os.Args) > 1 && os.Args[1] == "test-leave-command" { // the guard's last steps, and then what the shell finds
		openFiles() // as the guard does: the numbers that Go keeps for itself are given out
		if err := errors.Join(emptyInput(), leaveCommand(jobCommand{Command: "a command"})); err != nil {
			panic(err)
		}
		for range 3 {
			runtime.GC() // closes the files that this program has forgotten
			time.Sleep(20 * time.Millisecond)
		}
		data := make([]byte, 1000)
		n, err := syscall.Read(3, data)
		fmt.Println(string(data[:max(n, 0)]), err)
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func TestTheCommandIsStillThereWhenTheShellStarts(t *testing.T) {
	cmd := exec.Command("/proc/self/exe", "test-leave-command")
	cmd.Env = []string{"GODEBUG=containermaxprocs=0"} // a sandbox shows no cgroup, and here Go would keep one open as file 3
	out, err := cmd.CombinedOutput()
	if err != nil || !strings.Contains(string(out), `"command":"a command"`) {
		t.Errorf("file 3 has %s, %v", out, err)
	}
}

type hostJob struct {
	t      *testing.T
	folder string
	spec   JobSpec
	f      *fakeKrater
	cg     cgroup
}

var testService cgroup

func newHostJob(t *testing.T, f *fakeKrater) *hostJob {
	t.Helper()
	sif := os.Getenv("KRATER_TEST_SIF")
	if sif == "" {
		t.Skip("KRATER_TEST_SIF isn't set")
	}
	if testService == "" {
		var err error
		if testService, err = delegatedCgroup(); err != nil {
			t.Fatal(err)
		}
	}
	folder, err := os.MkdirTemp(os.Getenv("KRATER_TEST_DIR"), "test-")
	if err != nil {
		t.Fatal(err)
	}
	var relay RelaySpec
	if err := json.Unmarshal([]byte(os.Getenv("KRATER_TEST_RELAY")), &relay); err != nil {
		t.Fatal(err)
	}
	j := &hostJob{t: t, folder: folder, f: f, spec: JobSpec{Version: 1, SIF: sif, Relay: relay,
		Resolvers: []string{os.Getenv("KRATER_TEST_RESOLVER")},
		Limits:    Limits{MemoryBytes: 512 << 20, CPUs: 2, Processes: 128, DiskBytes: 1 << 30, DiskReserve: 1 << 20, SharedBytes: 1 << 30}}}
	if j.cg, err = newJobCgroup(testService, filepath.Base(folder), j.spec.Limits); err != nil {
		t.Fatal(err)
	}
	j.spec.Cgroup = string(j.cg)
	t.Cleanup(func() {
		for _, leaf := range []string{"box", "keeper"} {
			if pids, err := j.cg.child(leaf).pids(); err != nil || len(pids) > 0 {
				t.Errorf("left running in %s: %v, %v", leaf, pids, err)
				_ = j.cg.child(leaf).kill(10 * time.Second)
			}
		}
		j.cg.remove()
		_ = os.RemoveAll(folder)
	})
	j.stopBy(time.Now().Add(time.Hour))
	return j
}

func (j *hostJob) write(name string, v any) {
	data, _ := json.Marshal(v)
	if err := os.WriteFile(filepath.Join(j.folder, name), data, 0o600); err != nil {
		j.t.Fatal(err)
	}
}

func (j *hostJob) stopBy(at time.Time) {
	if err := os.WriteFile(filepath.Join(j.folder, "stop-by"), []byte(at.Format(time.RFC3339)), 0o600); err != nil {
		j.t.Error(err) // not Fatal: stopWhen calls this beside the test
	}
}

// stopWhen gives the job a deadline as soon as `ready` says so, and tells when. The test doesn't end before this does.
func (j *hostJob) stopWhen(ready func() bool, lead time.Duration) <-chan time.Time {
	over, done, told := make(chan struct{}), make(chan struct{}), make(chan time.Time, 1)
	go func() {
		defer close(done)
		for !ready() {
			select {
			case <-over:
				return
			case <-time.After(50 * time.Millisecond):
			}
		}
		now := time.Now()
		told <- now
		j.stopBy(now.Add(lead))
	}()
	j.t.Cleanup(func() { close(over); <-done })
	return told
}

// image makes a SIF file the one that Krater named.
func (j *hostJob) image(path string) {
	j.t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		j.t.Fatal(err)
	}
	j.spec.SIF, j.spec.SIFBytes, j.spec.SIFSHA256 = path, int64(len(data)), fmt.Sprintf("%x", sha256.Sum256(data))
}

func (j *hostJob) run(command string) int {
	j.t.Helper()
	j.f.command = command
	if j.spec.SIFSHA256 == "" {
		j.image(j.spec.SIF)
	}
	j.write("job.json", j.spec)
	j.write("env.json", map[string]string{"KRATER_RUNNER_URL": j.f.server.URL, "KRATER_JOB_TOKEN": j.f.token})
	return sifJob(j.folder)
}

// box is a sandbox for the job without the runner around it. Its copy of this program is where the user can write, as in
// the agent's own folder.
func (j *hostJob) box() *apptainerBox {
	j.t.Helper()
	for _, dir := range []string{"data", "work", "run"} {
		_ = os.MkdirAll(filepath.Join(j.folder, dir), 0o700)
	}
	exe := filepath.Join(j.folder, "runner")
	if data, err := os.ReadFile("/proc/self/exe"); err != nil || os.WriteFile(exe, data, 0o700) != nil {
		j.t.Fatal("can't copy the runner")
	}
	relay, err := openRelay(j.spec.Relay)
	if err != nil {
		j.t.Fatal(err)
	}
	box := &apptainerBox{Exe: exe, SIF: j.spec.SIF, Data: filepath.Join(j.folder, "data"), Work: filepath.Join(j.folder, "work"),
		Run: filepath.Join(j.folder, "run"), Cgroup: j.cg, Limits: j.spec.Limits, Resolvers: j.spec.Resolvers, Relay: relay}
	j.t.Cleanup(func() {
		if err := box.Close(); err != nil {
			j.t.Error(err)
		}
		relay.Close()
	})
	return box
}

func (j *hostJob) log() string { return string(j.f.object("logs/attempt-1.log")) }

func (j *hostJob) wantExit(codes ...int) {
	j.t.Helper()
	j.f.mu.Lock()
	defer j.f.mu.Unlock()
	if !slices.Equal(j.f.exitCodes, codes) {
		j.t.Errorf("Krater got the exit codes %v, want %v", j.f.exitCodes, codes)
	}
}

func TestSandboxedJobRestoresRunsAndSaves(t *testing.T) {
	f := newFakeKrater(t)
	f.resumed = true
	f.objects["checkpoints/step.txt"] = []byte("41")
	f.secrets = map[string]string{"HF_TOKEN": "it's $HOME `id` \"secret\""}
	j := newHostJob(t, f)

	code := j.run(`set -e
echo "dirs $KRATER_CHECKPOINT_DIR $KRATER_OUTPUT_DIR $KRATER_INPUT_DIR home=$HOME pwd=$(pwd)"
echo "resumed=$KRATER_RESUMED attempt=$KRATER_ATTEMPT id=$(id -u) shared=${KRATER_SHARED_DIR:-none}"
env | grep -c KRATER_JOB_TOKEN || true
[ "$HF_TOKEN" = "it's \$HOME \` + "`id\\`" + ` \"secret\"" ] && echo secret arrived whole
expr $(cat $KRATER_CHECKPOINT_DIR/step.txt) + 1 > $KRATER_CHECKPOINT_DIR/step.txt
echo result > $KRATER_OUTPUT_DIR/result.txt
echo to stderr >&2
python3 -c 'import threading; t=threading.Thread(target=lambda: print("a thread ran")); t.start(); t.join()'
exit 7`)

	if code != 0 {
		t.Errorf("sif-job ended with %d", code)
	}
	j.wantExit(7)
	if got := string(f.object("checkpoints/step.txt")); got != "42\n" {
		t.Errorf("the saved checkpoint is %q", got)
	}
	if got := string(f.object("outputs/result.txt")); got != "result\n" {
		t.Errorf("the saved output is %q", got)
	}
	for _, want := range []string{"dirs /krater/checkpoints /krater/outputs /krater/inputs home=/krater pwd=/krater",
		"resumed=1 attempt=1", "shared=none", "\n0\n", "secret arrived whole", "to stderr", "a thread ran"} {
		if !strings.Contains(j.log(), want) {
			t.Errorf("the job's log lacks %q:\n%s", want, j.log())
		}
	}
	for _, private := range []string{j.folder, "127.0.0.1:", "krater-guard", f.token} {
		if strings.Contains(j.log(), private) {
			t.Errorf("the job's log has %q:\n%s", private, j.log())
		}
	}
}

// generator is the first kind of real job: a model server on loopback, a client that asks it for items one by one,
// and progress in the checkpoint folder.
const generator = `python3 - <<'P'
import http.server, os, pathlib, threading, time, urllib.request
class Model(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = ("answer" + self.path).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 8080), Model)
threading.Thread(target=server.serve_forever, daemon=True).start()
progress = pathlib.Path(os.environ["KRATER_CHECKPOINT_DIR"]) / "progress.txt"
done = progress.read_text().splitlines() if progress.exists() else []
print("starting at item", len(done), flush=True)
for i in range(len(done), 40):
    answer = urllib.request.urlopen(f"http://127.0.0.1:8080/{i}", timeout=5).read().decode()
    done.append(answer)
    part = progress.with_name(".progress.part")
    part.write_text("\n".join(done) + "\n"); part.replace(progress)
    time.sleep(0.25)
(pathlib.Path(os.environ["KRATER_OUTPUT_DIR"]) / "all.txt").write_text("\n".join(done) + "\n")
print("finished", flush=True)
P`

func TestSandboxAGeneratorStoppedForTheMachineGoesOnElsewhere(t *testing.T) {
	f := newFakeKrater(t)
	first := newHostJob(t, f)
	first.stopWhen(func() bool { // the machine is needed once a few items are there
		done, _ := os.ReadFile(filepath.Join(first.folder, "data", "checkpoints", "progress.txt"))
		return strings.Count(string(done), "\n") > 3
	}, 0)

	if code := first.run(generator); code != ExitInterrupted {
		t.Fatalf("sif-job ended with %d, want %d:\n%s", code, ExitInterrupted, first.log())
	}
	first.wantExit() // no exit report: Krater moves the job
	saved := strings.Count(string(f.object("checkpoints/progress.txt")), "\n")
	if saved < 2 || saved >= 40 {
		t.Fatalf("%d items were saved at the stop", saved)
	}

	f.resumed = true
	second := newHostJob(t, f) // another folder, as on another machine
	if code := second.run(generator); code != 0 {
		t.Fatalf("the resumed job ended with %d:\n%s", code, second.log())
	}
	second.wantExit(0)
	if !strings.Contains(second.log(), fmt.Sprintf("starting at item %d\n", saved)) {
		t.Errorf("it didn't go on at item %d:\n%s", saved, second.log())
	}
	var want strings.Builder
	for i := range 40 {
		fmt.Fprintf(&want, "answer/%d\n", i)
	}
	if got := string(f.object("outputs/all.txt")); got != want.String() {
		t.Errorf("the result isn't whole:\n%s", got)
	}
}

func TestSandboxAStopReachesEveryProcessOnceAndTheRestIsKilled(t *testing.T) {
	f := newFakeKrater(t)
	f.stopAfter = 3
	j := newHostJob(t, f)
	start := time.Now()
	j.run(`trap 'echo got TERM; echo last > $KRATER_CHECKPOINT_DIR/last.txt; exit 3' TERM
(setsid sh -c 'trap "" TERM; while :; do sleep 1; done' &)
while :; do sleep 0.2; done`)
	j.wantExit(3)
	if n := strings.Count(j.log(), "got TERM"); n != 1 {
		t.Errorf("the command got SIGTERM %d times:\n%s", n, j.log())
	}
	if string(f.object("checkpoints/last.txt")) != "last\n" {
		t.Error("what it saved after SIGTERM isn't uploaded")
	}
	if time.Since(start) > 25*time.Second {
		t.Errorf("the stop took %s", time.Since(start))
	}
}

func TestSandboxLinksAndPipesOfAHostileJobLeadNowhere(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	secret := filepath.Join(j.folder, "state", "secret.txt") // in the job's folder on the host, never in the sandbox
	if err := os.MkdirAll(filepath.Dir(secret), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(secret, []byte("HOST SECRET"), 0o600); err != nil {
		t.Fatal(err)
	}
	f.syncSeconds = 1
	code := j.run(fmt.Sprintf(`cd $KRATER_CHECKPOINT_DIR
ln -s %[1]s link; ln -s ../../env.json token; ln -s ../../../../../../etc/passwd passwd; ln -s ../../state dir
mkfifo pipe; echo fine > fine.txt
# Swap a file for a link, over and over, while the runner uploads.
i=0; while [ $i -lt 1500 ]; do echo $i > a; mv a swap; ln -sf %[1]s b; mv b swap; i=$((i+1)); done
rm -rf $KRATER_OUTPUT_DIR; ln -s ../state $KRATER_OUTPUT_DIR`, secret))
	if code != 0 {
		t.Errorf("sif-job ended with %d:\n%s", code, j.log())
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	for name, data := range f.objects {
		for _, private := range []string{"HOST SECRET", "root:", f.token} {
			if bytes.Contains(data, []byte(private)) {
				t.Errorf("%s was uploaded with the host's %q", name, private)
			}
		}
	}
	if string(f.objects["checkpoints/fine.txt"]) != "fine\n" {
		t.Errorf("the ordinary file is missing: %v", keys(f.objects))
	}
	if data, _ := os.ReadFile(secret); string(data) != "HOST SECRET" {
		t.Error("the host's file changed")
	}
}

func TestSandboxProjectsDontSeeEachOthersSharedFolder(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	root := filepath.Join(j.folder, "shared")
	for _, dir := range []string{"mine", "theirs"} {
		if err := os.MkdirAll(filepath.Join(root, dir), 0o700); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "theirs", "model"), []byte("theirs"), 0o600); err != nil {
		t.Fatal(err)
	}
	j.spec.Shared, j.spec.SharedScope = filepath.Join(root, "mine"), "machine"
	j.run(`echo "$KRATER_SHARED_DIR $KRATER_SHARED_SCOPE $KRATER_SHARED_GB"; echo weights > $KRATER_SHARED_DIR/model
ls -a $KRATER_SHARED_DIR/..; cat $KRATER_SHARED_DIR/../theirs/model /krater-shared/../../theirs/model
ln -s ../theirs/model $KRATER_SHARED_DIR/link; cat $KRATER_SHARED_DIR/link; exit 0`)
	if !strings.Contains(j.log(), "/krater-shared machine 1\n") || strings.Contains(j.log(), "\ntheirs\n") {
		t.Errorf("log:\n%s", j.log())
	}
	if data, _ := os.ReadFile(filepath.Join(root, "mine", "model")); string(data) != "weights\n" {
		t.Errorf("the model isn't in the shared folder: %q", data)
	}
}

func TestSandboxAJobSeesOnlyItsOwnModelsAndCantChangeThem(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	keepWas := keepFrom
	keepFrom = 10
	t.Cleanup(func() { keepFrom = keepWas })
	want := f.tinyModel(1)
	f.public = true
	id := hexSum([]byte("layer-0.bin" + want["layer-0.bin"]))
	store := filepath.Join(j.folder, "store")
	other := filepath.Join(store, keptFiles, strings.Repeat("ab", 32))
	must(t, errors.Join(os.MkdirAll(filepath.Dir(other), 0o700), os.WriteFile(other, []byte("theirs"), 0o444)))
	j.spec.Models, j.spec.Limits.ModelsBytes = store, 1<<30
	j.run(`m=$KRATER_MODEL_DIR/layer-0.bin; echo "size $(wc -c < $m)"; ls /.krater/models | sed 's/^/sees /'
for try in "echo x > /.krater/models/new" "echo x >> $m" "chmod 666 $m" "rm /.krater/models/` + id + `" "ln /.krater/models/` + id + ` /krater/own" "mount -o remount,rw /.krater/models" "cat /.krater/models/../../store/.krater/files/*"; do
  if sh -c "$try" 2>/dev/null; then echo "DONE $try"; fi
done; exit 0`)
	if log := j.log(); !strings.Contains(log, "size 100\n") || strings.Count(log, "sees ") != 1 || !strings.Contains(log, "sees "+id) || strings.Contains(log, "DONE") {
		t.Errorf("log:\n%s", log)
	}
	kept, err := os.ReadFile(filepath.Join(store, keptFiles, id))
	if err != nil || string(kept) != want["layer-0.bin"] {
		t.Errorf("the store has %q, %v", kept, err)
	}
}

func TestSandboxAJobThatTakesTooMuchDiskIsStopped(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.Limits.DiskBytes = 64 << 20
	j.run(`dd if=/dev/zero of=/tmp/big bs=1M count=200 2>/dev/null; sleep 60; exit 0`)
	if !strings.Contains(j.log(), "asked for 0 GB of disk") {
		t.Errorf("log:\n%s", j.log())
	}
}

func TestSandboxAFullDiskGivesTheJobBack(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.Limits.DiskReserve = 1 << 50
	if code := j.run("sleep 60"); code != ExitInterrupted {
		t.Errorf("sif-job ended with %d, want %d", code, ExitInterrupted)
	}
	j.wantExit()
}

func TestSandboxACommandsOwnExitCodesAreNotTheRunners(t *testing.T) {
	for _, code := range []int{ExitUnsafe, ExitInterrupted} {
		f := newFakeKrater(t)
		if got := newHostJob(t, f).run(fmt.Sprintf("exit %d", code)); got != 0 {
			t.Errorf("a command that exits with %d made the runner say %d", code, got)
		}
	}
}

func TestSandboxAnUnknownJobFileIsRefused(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.Version = 99
	if code := j.run("true"); code != ExitMisfit || f.starts != 0 {
		t.Errorf("sif-job ended with %d after %d starts", code, f.starts)
	}
}

func TestSandboxAFolderOnANetworkIsRefused(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	for what, change := range map[string]func(){
		"the scope site":       func() { j.spec.SharedScope = "site" },
		"no limit":             func() { j.spec.SharedScope, j.spec.Limits.SharedBytes = "machine", 0 },
		"a scope with no name": func() { j.spec.SharedScope, j.spec.Limits.SharedBytes = "", 1<<30 },
	} {
		j.spec.Shared = filepath.Join(j.folder, "shared")
		change()
		if code := j.run("true"); code != SetupFailed || f.starts != 0 {
			t.Errorf("%s: sif-job ended with %d after %d starts", what, code, f.starts)
		}
	}
}

// Each protection is taken away in turn. The guard must refuse, and the runner must never tell Krater it started.
func TestSandboxAWeakenedSandboxStartsNothing(t *testing.T) {
	without := func(drop ...string) func([]string) []string {
		return func(args []string) []string {
			var out []string
			for i := 0; i < len(args); i++ {
				if at := slices.Index(drop, args[i]); at >= 0 {
					if at+1 < len(drop) && drop[at+1] == "*" {
						i++
					}
					continue
				}
				out = append(out, args[i])
			}
			return out
		}
	}
	with := func(extra ...string) func([]string) []string {
		return func(args []string) []string { return append(args, extra...) }
	}
	cases := map[string]struct {
		alter func([]string) []string
		says  string
	}{
		"no system call filter": {without("--security", "*"), "filter"},
		"no /proc of its own":   {with("--no-mount", "proc"), "/proc"},
		"a host name":           {without("--uts", "--hostname", "*"), "name"},
		"the host's processes":  {func(a []string) []string { return append(without("--containall")(a), "--ipc", "--contain") }, "pid namespace"},
		"the host's IPC":        {func(a []string) []string { return append(without("--containall")(a), "--pid", "--contain") }, "ipc namespace"},
		"a folder of the host":  {with("--bind", "/usr/share:/mnt"), "/mnt"},
		"a socket folder":       {with("--bind", "/var/lib:/run/host"), "/run/host"},
		"a writable image":      {with("--writable-tmpfs"), "/ (can be written|is on a file system)"},
		"another GPU":           {with("--bind", "/dev/nvidia0:/dev/nvidia0"), "/dev/nvidia0"},
		"root's name":           {with("--fakeroot"), "root in the container"},
		"the image's own scripts": {func(a []string) []string {
			i := slices.IndexFunc(a, func(s string) bool { return strings.HasSuffix(s, ":"+imageMeta+":ro") })
			return slices.Delete(a, i-1, i+1)
		}, "scripts aren't hidden"},
		"a runner it can change": {func(a []string) []string {
			for i, s := range a {
				if strings.HasSuffix(s, guardPath+":ro") {
					a[i] = strings.TrimSuffix(s, ":ro")
				}
			}
			return a
		}, "guard can be written"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			j := newHostJob(t, newFakeKrater(t))
			box := j.box()
			box.alter = c.alter
			var out bytes.Buffer
			_, err := box.Start("echo RAN", nil, &out)
			if err == nil || !regexp.MustCompile(c.says).MatchString(err.Error()) || strings.Contains(out.String(), "RAN") {
				t.Errorf("error %v, output %q; want a refusal that says %q", err, out.String(), c.says)
			}
			if errors.Is(err, errJobFault) {
				t.Error("the job's image was blamed for it")
			}
		})
	}
}

func TestSandboxNoRulesNoJob(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.SiteNetworks = []string{"not a network"}
	if code := j.run("true"); code != ExitUnsafe || f.starts != 0 {
		t.Errorf("sif-job ended with %d after %d starts, want %d and none", code, f.starts, ExitUnsafe)
	}
}

// KRATER_TEST_PEERS are addresses (host:port) of other machines on this machine's networks, each with a web server:
// on a second link, on a link with public numbers, and behind a route in a table of its own.
func TestSandboxAJobReachesNoOtherMachineOfTheSite(t *testing.T) {
	peers := strings.Fields(os.Getenv("KRATER_TEST_PEERS"))
	if len(peers) == 0 {
		t.Skip("KRATER_TEST_PEERS isn't set")
	}
	// And the machine itself, on a port like the one on which its agent passes models on (share.go).
	own, err := net.Listen("tcp4", "0.0.0.0:0")
	must(t, err)
	defer own.Close()
	addrs, err := net.InterfaceAddrs()
	must(t, err)
	for _, a := range addrs {
		if n, ok := a.(*net.IPNet); ok && n.IP.To4() != nil && !n.IP.IsLoopback() {
			peers = append(peers, net.JoinHostPort(n.IP.String(), strconv.Itoa(own.Addr().(*net.TCPAddr).Port)))
		}
	}
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	for _, peer := range peers {
		if err := dial("tcp", peer); err != nil {
			t.Fatalf("this machine itself doesn't reach %s, so the test proves nothing: %v", peer, err)
		}
	}
	j.run(`python3 - ` + strings.Join(peers, " ") + ` <<'P'
import socket, sys
for peer in sys.argv[1:] + ["44.30.0.3:443"]:
    host, port = peer.split(":")
    try: socket.create_connection((host, int(port)), 5); print("REACHED", peer)
    except OSError as e: print("blocked")
P`)
	if got := strings.Count(j.log(), "blocked\n"); got != len(peers) || !strings.Contains(j.log(), "REACHED 44.30.0.3:443") {
		t.Errorf("%d of %d peers are blocked:\n%s", got, len(peers), j.log())
	}
}

// KRATER_TEST_GPU is the device number of a GPU, on a machine with others: stand-ins made with mknod will do.
func TestSandboxAJobSeesItsOwnGPUsOnly(t *testing.T) {
	minor := os.Getenv("KRATER_TEST_GPU")
	if minor == "" {
		t.Skip("KRATER_TEST_GPU isn't set")
	}
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	n := 0
	_, _ = fmt.Sscan(minor, &n)
	j.spec.GPUs = []GPUDevice{{UUID: "GPU-test", Minor: n}}
	j.run(`echo devices: $(ls -d /dev/nvidia* /dev/dri 2>/dev/null); ls /.krater/libs; echo path=$LD_LIBRARY_PATH; echo x 2>/dev/null > /.krater/libs/libcuda.so.1 && echo WRITABLE; exit 0`)
	want := fmt.Sprintf("devices: /dev/nvidia-uvm /dev/nvidia%s /dev/nvidiactl\n", minor)
	if !strings.Contains(j.log(), want) || !strings.Contains(j.log(), "libcuda.so.1\npath=/.krater/libs\n") || strings.Contains(j.log(), "WRITABLE") {
		t.Errorf("want %q and the driver's library, read-only:\n%s", want, j.log())
	}
}

func TestTheDriversLibrariesAreFoundByName(t *testing.T) {
	got := findLibraries(`2 libs found in cache
	libcuda.so.1 (libc6,x86-64) => /lib/x86_64-linux-gnu/libcuda.so.1
	libcuda.so.1 (libc6) => /lib/i386-linux-gnu/libcuda.so.1
	libnvidia-gpucomp.so.550.54.14 (libc6,x86-64) => /lib/x86_64-linux-gnu/libnvidia-gpucomp.so.550.54.14
	libnvidia-ml.so.1 (libc6,x86-64) => /odd,path/libnvidia-ml.so.1
	libGLX_nvidia.so.0 (libc6,x86-64) => /lib/x86_64-linux-gnu/libGLX_nvidia.so.0
	libc.so.6 (libc6,x86-64) => /lib/x86_64-linux-gnu/libc.so.6`, "amd64")
	if len(got) != 2 || got["libcuda.so.1"] != "/lib/x86_64-linux-gnu/libcuda.so.1" || got["libnvidia-gpucomp.so.550.54.14"] == "" {
		t.Errorf("found %v", got)
	}
}

// Linux 6.14 to 7.2 kills what starts in a cgroup that was ended once (see forStart), so a second start needs a new one. Its
// limits must be the job's all the same, from its first instruction.
func TestSandboxEachStartHasACgroupOfItsOwnInTheLimits(t *testing.T) {
	j := newHostJob(t, newFakeKrater(t))
	box := j.box()
	leaves := map[string]bool{}
	for range 3 {
		var out capped
		out.max = 1 << 10
		cmd, _, err := box.start(j.spec.SIF, "echo RAN; sleep 60", nil, &out)
		if err != nil {
			t.Fatal(err)
		}
		pids, err := j.cg.child("box").pids()
		if err != nil || len(pids) == 0 {
			t.Fatalf("processes: %v, %v", pids, err)
		}
		for _, pid := range pids {
			data, _ := os.ReadFile(procFile(pid, "cgroup"))
			path := cgroupMount + strings.TrimPrefix(strings.TrimSpace(string(data)), "0::")
			if filepath.Dir(path) != string(j.cg.child("box")) {
				t.Errorf("a process is in %s, not in a start of the box", path)
			}
			leaves[path] = true
		}
		if err := j.cg.checkLimits(j.spec.Limits); err != nil {
			t.Error(err)
		}
		box.Kill(cmd)
		if pids, err := j.cg.child("box").pids(); err != nil || len(pids) > 0 {
			t.Errorf("left after the end: %v, %v", pids, err)
		}
	}
	if len(leaves) != 3 {
		t.Errorf("three starts were in %v", leaves)
	}
}

// What a first process that dies before it reads its order leaves to say.
func TestSandboxAStageThatEndsSaysWhy(t *testing.T) {
	for script, says := range map[string]string{
		"kill -9 $$":                            "(took no order|network didn't come up): it ended with signal: killed",
		"echo last word >&2; exit 3":            "(took no order|network didn't come up): it ended with exit status 3.*last word",
		"head -c 1 <&3 >/dev/null; kill -9 $$":  "(took no order|network didn't come up): it ended with signal: killed",
		"read -r line <&3; echo no way >&3; :;": "network didn't come up: no way",
	} {
		t.Run(script, func(t *testing.T) {
			j := newHostJob(t, newFakeKrater(t))
			box := j.box()
			if err := os.WriteFile(box.Exe+"-stage", []byte("#!/bin/sh\n[ $1 = keeper ] && exec cat <&3\n"+script+"\n"), 0o700); err != nil {
				t.Fatal(err)
			}
			box.Exe += "-stage"
			start := time.Now()
			_, _, err := box.start(j.spec.SIF, "", nil, io.Discard)
			if err == nil || !regexp.MustCompile("(?s)"+says).MatchString(err.Error()) {
				t.Errorf("%q: %v, want %q", script, err, says)
			}
			if time.Since(start) > 20*time.Second {
				t.Errorf("%q took %s", script, time.Since(start))
			}
		})
	}
}

// systemd ends a service's cgroup too, and keeps it when a process is stuck in it. What a new agent starts must live.
func TestSandboxAnAgentStartsInACgroupThatWasEnded(t *testing.T) {
	newHostJob(t, newFakeKrater(t)) // for testService
	service := testService.child("test-again")
	defer func() {
		for _, c := range []cgroup{service.child("job"), service.child("agent"), service} {
			_ = os.Remove(string(c))
		}
	}()
	for _, c := range []cgroup{service, service.child("agent")} {
		if err := os.Mkdir(string(c), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	number := func() uint64 {
		info, err := os.Stat(string(service.child("agent")))
		if err != nil {
			t.Fatal(err)
		}
		return info.Sys().(*syscall.Stat_t).Ino
	}
	before := number()
	if err := service.child("agent").kill(time.Second); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("/proc/self/exe", "test-service")
	cmd.SysProcAttr = &syscall.SysProcAttr{}
	dir, err := service.into(cmd.SysProcAttr)
	if err != nil {
		t.Fatal(err)
	}
	defer dir.Close()
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Errorf("%v: %s", err, out)
	}
	if number() == before {
		t.Error("the agent is in the cgroup that was ended")
	}
}

func TestASignalDoesntEndAWait(t *testing.T) {
	n := 0
	err := uninterrupted(func() error {
		if n++; n < 3 {
			return syscall.EINTR
		}
		return syscall.EPIPE
	})
	if n != 3 || !errors.Is(err, syscall.EPIPE) {
		t.Errorf("%d calls, %v", n, err)
	}
}
