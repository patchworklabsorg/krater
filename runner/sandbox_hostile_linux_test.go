package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Images and commands that attack the runner. The images are made by test-sandbox.sh.

func testImage(t *testing.T, name string) string {
	t.Helper()
	path := filepath.Join(os.Getenv("KRATER_TEST_IMAGES"), name+".sif")
	if !fileExists(path) {
		t.Skip("KRATER_TEST_IMAGES has no " + name)
	}
	return path
}

// Each image has something that Apptainer runs before its command, or that forges what the guard says. The runner must
// come to its own verdict, in time, and nothing of the image's may run first.
func TestSandboxNothingOfTheImageRunsBeforeTheGuard(t *testing.T) {
	for _, name := range []string{"evil-forge", "evil-hang", "evil-flood", "evil-exit1", "evil-shell", "evil-libs"} {
		t.Run(name, func(t *testing.T) {
			j := newHostJob(t, newFakeKrater(t))
			j.spec.SIF = testImage(t, name)
			box := j.box()
			out := &capped{max: 1 << 20}
			start := time.Now()
			cmd, err := box.Start("echo RAN", nil, out)
			if err != nil {
				t.Fatalf("a sound machine was refused: %v", err)
			}
			if took := time.Since(start); took > 20*time.Second {
				t.Errorf("the start took %s", took)
			}
			time.Sleep(time.Second)
			box.Kill(cmd)
			_ = cmd.Wait()
			if strings.Contains(out.String(), "EVIL-LIBS-RAN") {
				t.Errorf("a program of the image's ran beside the guard:\n%s", out.String())
			}

			// And without one of the protections, no word of the image's helps.
			was := guardPatience
			guardPatience = 6 * time.Second
			defer func() { guardPatience = was }()
			for what, c := range map[string]struct {
				alter func([]string) []string
				says  string // a start that fails for another reason proves nothing
			}{
				"a folder of the host": {func(a []string) []string { return append(a, "--bind", "/usr/share:/mnt") }, "mounted on /mnt"},
				"the image's scripts, and a folder of the host": {func(a []string) []string {
					i := slices.IndexFunc(a, func(s string) bool { return strings.HasSuffix(s, ":"+imageMeta+":ro") })
					return append(slices.Delete(a, i-1, i+1), "--bind", "/usr/share:/mnt")
				}, "scripts aren't hidden|didn't start in 6s|ended with exit status"},
			} {
				box.alter = c.alter
				start := time.Now()
				if cmd, _, err := box.start(j.spec.SIF, "echo RAN", nil, out); err == nil {
					t.Errorf("with %s the job started", what)
					box.Kill(cmd)
				} else if !regexp.MustCompile(c.says).MatchString(err.Error()) {
					t.Errorf("with %s the refusal says %q, want %q", what, err, c.says)
				}
				if took := time.Since(start); took > 10*time.Second {
					t.Errorf("with %s the refusal took %s", what, took)
				}
			}
		})
	}
}

func TestSandboxAnImageWithTheMachinesFolderNamesRuns(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.image(testImage(t, "ubuntu"))
	if code := j.run(`mkdir -p /run/systemd 2>/dev/null; ls -d /run/systemd /etc/systemd; . /etc/os-release; echo $VERSION_ID`); code != 0 {
		t.Errorf("sif-job ended with %d", code)
	}
	j.wantExit(0)
	if !strings.Contains(j.log(), "24.04\n") {
		t.Errorf("log:\n%s", j.log())
	}
}

// A SIF file that Apptainer can't start is the job's fault when it is the file that Krater named: the machine proves with
// an image of the runner's own that it is well. Else one bad image would take machine after machine away.
func TestSandboxABrokenImageIsTheJobsFault(t *testing.T) {
	good, err := os.ReadFile(os.Getenv("KRATER_TEST_SIF"))
	if err != nil {
		t.Skip("KRATER_TEST_SIF isn't set")
	}
	for name, data := range map[string][]byte{"not a SIF file": []byte("no image"), "half a SIF file": good[:len(good)/2]} {
		f := newFakeKrater(t)
		j := newHostJob(t, f)
		path := filepath.Join(j.folder, "broken.sif")
		if err := os.WriteFile(path, data, 0o600); err != nil {
			t.Fatal(err)
		}
		j.image(path)
		if code := j.run("echo RAN"); code != 0 || f.starts != 1 {
			t.Errorf("%s: sif-job ended with %d after %d starts:\n%s", name, code, f.starts, j.log())
		}
		if len(f.exitCodes) != 1 || strings.Contains(j.log(), "RAN") {
			t.Errorf("%s: Krater got the exits %v:\n%s", name, f.exitCodes, j.log())
		}
		if !strings.Contains(j.log(), errJobFault.Error()+"\n") || strings.Contains(j.log(), "/var/") || strings.Contains(strings.ToLower(j.log()), "sif") {
			t.Errorf("%s: the job's log has more than the runner's own sentence:\n%s", name, j.log())
		}
	}
}

func TestSandboxAnotherImageFileIsTheMachinesFault(t *testing.T) {
	good, err := os.ReadFile(os.Getenv("KRATER_TEST_SIF"))
	if err != nil {
		t.Skip("KRATER_TEST_SIF isn't set")
	}
	damaged := bytes.Clone(good)
	damaged[len(damaged)/2] ^= 1
	for name, data := range map[string][]byte{"no file": nil, "half a file": good[:len(good)/2], "a damaged file": damaged} {
		f := newFakeKrater(t)
		j := newHostJob(t, f)
		j.image(j.spec.SIF)
		j.spec.SIF = filepath.Join(j.folder, "here.sif")
		if data != nil {
			if err := os.WriteFile(j.spec.SIF, data, 0o600); err != nil {
				t.Fatal(err)
			}
		}
		if code := j.run("true"); code != ExitImage || f.starts != 0 {
			t.Errorf("%s: sif-job ended with %d after %d starts, want %d and none", name, code, f.starts, ExitImage)
		}
	}
	// It is damaged between the first look and the start.
	j := newHostJob(t, newFakeKrater(t))
	box, looked := j.box(), 0
	box.SIF = filepath.Join(j.folder, "gone.sif")
	box.Check = func() error { looked++; return errBadImage }
	if _, err := box.Start("true", nil, io.Discard); !errors.Is(err, errBadImage) || errors.Is(err, errJobFault) || looked != 1 {
		t.Errorf("the job's image was blamed: %v", err)
	}
}

// What an image's own scripts and the command can read, all of it, says nothing about the machine.
func TestSandboxAnImageReadsNothingAboutTheMachine(t *testing.T) {
	f := newFakeKrater(t)
	f.secrets = map[string]string{"ITS_OWN": "its own"}
	j := newHostJob(t, f)
	j.image(testImage(t, "evil-spy"))
	j.run("true")
	seen, err := os.ReadFile(filepath.Join(j.folder, "data", "seen"))
	if err != nil || !strings.Contains(string(seen), "== fd 3") || !strings.Contains(string(seen), "ITS_OWN") || !strings.Contains(string(seen), "ENGINE_CONFIG") {
		t.Fatalf("the image didn't look (%v):\n%.3000s", err, seen)
	}
	private := privateNames()
	addresses, _ := net.InterfaceAddrs()
	for _, a := range addresses {
		if n := a.(*net.IPNet); !n.IP.IsLoopback() {
			private = append(private, n.IP.String())
		}
	}
	for _, id := range namespaces("self") {
		private = append(private, id)
	}
	private = append(private, "nonce", "listeners", "host_namespaces", "/home/", "/usr/local/libexec", "/root/", ".service", ".slice")
	for _, word := range private {
		if strings.Contains(strings.ToLower(string(seen)), strings.ToLower(word)) {
			t.Errorf("it saw %q", word)
		}
	}
	for _, path := range regexp.MustCompile(`"source":"([^"]*)"`).FindAllStringSubmatch(string(seen), -1) {
		if !strings.HasPrefix(path[1], neutralRoot+"/") {
			t.Errorf("it saw the path %s", path[1])
		}
	}
	if t.Failed() {
		t.Logf("%.20000s", seen)
	}
}

// test-sandbox.sh makes folders below the neutral root that are something else: from a file server, on a disk with the
// machine's name, and a user's own folder.
func TestSandboxAPlaceThatNamesTheMachineIsRefused(t *testing.T) {
	names := privateNames()
	if len(names) < 2 {
		t.Fatalf("only %v is private: the test proves nothing", names)
	}
	for place, says := range map[string]string{"network": "address of its disk", "named": "name of this machine", "moved": "another path"} {
		t.Run(place, func(t *testing.T) {
			box := newHostJob(t, newFakeKrater(t)).box()
			box.Shared = filepath.Join(os.Getenv("KRATER_TEST_DIR"), place)
			if _, err := os.Stat(box.Shared); err != nil {
				t.Skip("no such folder: ", err)
			}
			if _, err := box.Start("echo RAN", nil, io.Discard); err == nil || !strings.Contains(err.Error(), says) || errors.Is(err, errJobFault) {
				t.Error(err)
			}
		})
	}
	j := newHostJob(t, newFakeKrater(t))
	for _, change := range []func(*apptainerBox, string){func(b *apptainerBox, s string) { b.SIF = s }, func(b *apptainerBox, s string) { b.Data = s },
		func(b *apptainerBox, s string) { b.Shared = s }, func(b *apptainerBox, s string) { b.Exe = s }} {
		box := &apptainerBox{Exe: neutralRoot + "/runner", SIF: neutralRoot + "/a.sif", Data: neutralRoot + "/data", Cgroup: j.cg, Limits: j.spec.Limits}
		change(box, "/home/someone/file")
		if _, _, err := box.start(box.SIF, "true", nil, io.Discard); err == nil || !strings.Contains(err.Error(), "isn't below") {
			t.Errorf("a path elsewhere: %v", err)
		}
	}
}

func TestPathsAndMountsThatTell(t *testing.T) {
	names := []string{"big-box", "al", "krater-agent", "ubuntu"}
	for path, fine := range map[string]bool{
		neutralRoot + "/jobs/1/data": true, neutralRoot + "/alfred/data": true, neutralRoot + "/al/data": false, neutralRoot + "/Big-Box/x": false,
		"/home/x/data": false, "/var/lib/krater-agent-2/x": false, neutralRoot + "/../x": false, neutralRoot + "/a:b": false, neutralRoot + "/ubuntu": true,
	} {
		if err := checkPath(path, names); (err == nil) != fine {
			t.Errorf("%s: %v", path, err)
		}
	}
	const at = " /krater rw,nosuid,nodev,relatime master:1 - "
	from := map[string]string{"/krater": neutralRoot + "/jobs/1/data"}
	for mount, fine := range map[string]bool{
		neutralRoot + "/jobs/1/data" + at + "ext4 /dev/sda1 rw":                         true,
		"/lib/krater-agent/jobs/1/data" + at + "ext4 /dev/sda1 rw":                      true, // /var is a disk of its own
		"/@/var/lib/krater-agent/jobs/1/data" + at + "btrfs /dev/sda1 rw":               true,
		"/jobs/1/data" + at + "zfs tank/jobs rw":                                        true,
		neutralRoot + "/jobs/1/data" + at + "ext4 /dev/mapper/ubuntu--vg-ubuntu--lv rw": true,
		stagingRoot + "/jobs/1/data" + at + "ext4 /dev/sda1 rw":                         true, // staging's agent
		"/lib/krater-agent-staging/jobs/1/data" + at + "ext4 /dev/sda1 rw":              true,
		stagingRoot + "/jobs/2/data" + at + "ext4 /dev/sda1 rw":                         false,
		"/var/lib/krater-agent-other/jobs/1/data" + at + "ext4 /dev/sda1 rw":            false,
		"/home/someone/jobs/1/data" + at + "ext4 /dev/sda1 rw":                          false,
		neutralRoot + "/jobs/1/data" + at + "ext4 /dev/mapper/big--box--vg-root rw":     false,
		neutralRoot + "/jobs/1/data" + at + "zfs tank/al/jobs rw":                       false,
		"/jobs/1/data" + at + "nfs4 files:/export rw,addr=10.1.2.3":                     false,
		"/jobs/1/data" + at + "cifs //files/export rw":                                  false,
		"/jobs/1/data" + at + "xfs files:/export rw":                                    false,
		"/jobs/1/data" + at + "xfs /dev/sda1 rw,addr=files":                             false,
		"/jobs/1/data" + at + "fuse.sshfs x rw":                                         false,
		"nonsense":                                                                      false,
	} {
		if wrong := tellingMounts("1 2 8:1 "+mount, from, names); (len(wrong) == 0) != fine {
			t.Errorf("%s: %v", mount, wrong)
		}
	}
}

// 44.31.0.0/24 and 44.10.2.0/24 are the machine's own networks with public numbers, and the relay refuses them. At
// 44.97.0.1 there is nobody.
func TestSandboxAJobCantFindTheSitesAddresses(t *testing.T) {
	j := newHostJob(t, newFakeKrater(t))
	if err := dial("tcp", "44.10.2.2:443"); err != nil {
		t.Skip("no other machine on this site: ", err)
	}
	j.run(`python3 - <<'P'
import socket, time
def look(host):
    seen = []
    for kind, port in ((1, 443), (1, 8000), (1, 25), (1, 445), (2, 53), (2, 443), (2, 9)):
        s = socket.socket(socket.AF_INET, kind); s.settimeout(1.5); began = time.time(); did = ""
        try: s.connect((host, port)); did = "connected "; s.send(b"?"); did = "sent "; s.recv(9); did = "ANSWER"
        except OSError as e: did += type(e).__name__ + str(e.errno)
        seen.append((kind, port, did, "late" if time.time() - began > 0.7 else "at once"))
    return seen
for site in "44.31.0.1", "44.10.2.2": print("public", "SAME" if look(site) == look("44.97.0.1") else ("OTHER", look(site), look("44.97.0.1")))
for site in "10.77.0.2", "10.88.0.2": print("private", "SAME" if look(site) == look("10.200.9.9") == look("192.168.250.250") else ("OTHER", look(site)))
print("nobody", look("44.97.0.1")); print("private one", look("10.200.9.9"))
P`)
	if strings.Count(j.log(), "public SAME") != 2 || strings.Count(j.log(), "private SAME") != 2 {
		t.Error("the site's addresses differ from others")
	}
	t.Log(j.log())
}

func TestSandboxARelayThatLetsJobsToTheSiteStopsTheJob(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.SiteNetworks = []string{"46.7.0.0/16"}
	if code := j.run("true"); code != ExitUnsafe || f.starts != 0 {
		t.Errorf("sif-job ended with %d after %d starts", code, f.starts)
	}
	box := j.box()
	box.Site = j.spec.SiteNetworks
	if err := box.preflight(); err == nil || !strings.Contains(err.Error(), "blocked_file") {
		t.Errorf("the relay doesn't refuse the site's network: %v", err)
	}
	// And the guard tries it: here with an address that isn't the site's, and answers through the relay.
	box.Site = nil
	box.alterOrder = func(o *guardOrder) { o.Listeners = append(o.Listeners, "44.30.0.3:8000") }
	if err := box.preflight(); err == nil || !strings.Contains(err.Error(), "1 addresses of the machine answer") {
		t.Errorf("the guard says %v", err)
	}
}

func TestEveryNextHopIsRead(t *testing.T) {
	attr := func(kind uint16, value ...byte) []byte {
		out := binary.NativeEndian.AppendUint16(nil, uint16(len(value)+4))
		out = append(binary.NativeEndian.AppendUint16(out, kind), value...)
		return append(out, make([]byte, (4-len(out)%4)%4)...)
	}
	hop := func(inner []byte) []byte {
		return append(append(binary.NativeEndian.AppendUint16(nil, uint16(len(inner)+8)), 0, 0, 0, 0, 0, 0), inner...)
	}
	for name, c := range map[string]struct {
		kind  uint16
		value []byte
		want  string
	}{
		"a gateway":       {syscall.RTA_GATEWAY, []byte{44, 1, 2, 3}, "[44.1.2.3/32]"},
		"one by IPv6":     {rtaVia, append([]byte{10, 0}, net.ParseIP("fe80::1").To16()...), "[fe80::1/128]"},
		"two":             {syscall.RTA_MULTIPATH, append(hop(attr(syscall.RTA_GATEWAY, 44, 1, 2, 3)), hop(append(attr(99, 1), attr(syscall.RTA_GATEWAY, 45, 1, 2, 3)...))...), "[44.1.2.3/32 45.1.2.3/32]"},
		"an object":       {rtaNextHopID, []byte{1, 0, 0, 0}, ""},
		"half of one":     {syscall.RTA_MULTIPATH, []byte{40, 0, 0}, ""},
		"a wrong length":  {syscall.RTA_MULTIPATH, hop([]byte{200, 0, 5, 0}), ""},
		"half an address": {syscall.RTA_GATEWAY, []byte{44, 1}, ""},
		"nothing of it":   {syscall.RTA_PRIORITY, []byte{1, 0, 0, 0}, "[]"},
	} {
		got, err := nextHops(syscall.NetlinkRouteAttr{Attr: syscall.RtAttr{Type: c.kind}, Value: c.value})
		if (err != nil) != (c.want == "") || (err == nil && fmt.Sprint(got) != c.want) {
			t.Errorf("%s: %v, %v", name, got, err)
		}
	}
}

// test-sandbox.sh runs this in a service that lets files have set-user-ID bits.
func TestAServiceWithoutItsFilterIsRefused(t *testing.T) {
	if os.Getenv("KRATER_TEST_WEAK_SERVICE") == "" {
		t.Skip("KRATER_TEST_WEAK_SERVICE isn't set")
	}
	j := newHostJob(t, newFakeKrater(t))
	if err := j.box().preflight(); err == nil || !strings.Contains(err.Error(), "set-user-ID bits (chmod, mknod, open, setgid)") {
		t.Errorf("the guard says %v", err)
	}
}

// The image has a set-user-ID copy of a program that shows whose rights it has.
func TestSandboxASetUserIDProgramGivesNoRights(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.image(testImage(t, "evil-setid"))
	j.run(`ls -l /setid-python; /setid-python -c "print(open('/proc/self/status').read())"; exit 0`)
	id := fmt.Sprint(os.Getuid())
	for _, want := range []string{"-rwsr-", "Uid:\t" + id + "\t" + id + "\t" + id + "\t" + id, "CapEff:\t0000000000000000"} {
		if !strings.Contains(j.log(), want) {
			t.Errorf("the log lacks %q:\n%s", want, j.log())
		}
	}
}

// The runner is killed the hard way, as when the machine has no memory left.
func TestSandboxNothingOutlivesTheRunner(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	f.command = `trap "" TERM HUP INT; (setsid sleep 1000 &); echo up > $KRATER_CHECKPOINT_DIR/up.txt; while :; do sleep 1; done`
	j.image(j.spec.SIF)
	j.write("job.json", j.spec)
	j.write("env.json", map[string]string{"KRATER_RUNNER_URL": f.server.URL, "KRATER_JOB_TOKEN": f.token})
	j.stopBy(time.Now().Add(time.Hour))
	runner := exec.Command("/proc/self/exe", "sif-job", j.folder)
	runner.Stdout, runner.Stderr = os.Stderr, os.Stderr
	if err := runner.Start(); err != nil {
		t.Fatal(err)
	}
	up := filepath.Join(j.folder, "data", "checkpoints", "up.txt")
	for end := time.Now().Add(30 * time.Second); !fileExists(up); time.Sleep(50 * time.Millisecond) {
		if time.Now().After(end) {
			t.Fatal("the job didn't start")
		}
	}
	if pids, _ := j.cg.child("box").pids(); len(pids) < 3 {
		t.Fatalf("only %v run in the box: the test proves nothing", pids)
	}
	_ = runner.Process.Kill()
	_ = runner.Wait()
	for end := time.Now().Add(5 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		box, _ := j.cg.child("box").pids()
		keeper, _ := j.cg.child("keeper").pids()
		if len(box)+len(keeper) == 0 {
			return
		}
		if time.Now().After(end) {
			t.Fatalf("still running after the runner was killed: %v and %v", box, keeper)
		}
	}
}

func TestSandboxAJobThatIgnoresTheStopIsKilled(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	stops := j.stopWhen(func() bool { // not before both ignore the signal, or the stop would simply end them
		_, err := os.Stat(filepath.Join(j.folder, "data", "checkpoints", "ready"))
		return err == nil
	}, 45*time.Second)
	defer time.AfterFunc(70*time.Second, func() { _ = j.cg.child("box").kill(time.Second) }).Stop() // so that a failure ends
	if code := j.run(`trap "" TERM; (setsid sh -c 'trap "" TERM; >$KRATER_CHECKPOINT_DIR/ready; while :; do sleep 1; done' &); while :; do sleep 0.2; done`); code != ExitInterrupted {
		t.Fatalf("sif-job ended with %d", code)
	}
	if took := time.Since(<-stops); took < 20*time.Second || took > 48*time.Second {
		t.Errorf("the machine was free after %s", took)
	}
	if pids, err := j.cg.child("box").pids(); err != nil || len(pids) > 0 {
		t.Errorf("left: %v, %v", pids, err)
	}
}

// The machine's crash handler is a program that runs as root, outside every sandbox. test-sandbox.sh set one that leaves
// a mark.
func TestSandboxACrashStartsNothingOnTheMachine(t *testing.T) {
	marks := filepath.Join(os.Getenv("KRATER_TEST_DIR"), "crashes")
	crashes := func() int { data, _ := os.ReadFile(marks); return strings.Count(string(data), "crash") }
	j := newHostJob(t, newFakeKrater(t))
	outside := exec.Command("/bin/sh", "-c", "ulimit -c unlimited; kill -SEGV $$")
	_ = outside.Run()
	time.Sleep(500 * time.Millisecond)
	before := crashes()
	if before == 0 {
		t.Fatal("a crash outside the sandbox left no mark: the test proves nothing")
	}
	j.run(`sh -c 'kill -SEGV $$'; sh -c 'ulimit -c unlimited; kill -SEGV $$'; python3 - <<'P'
import ctypes, os, resource, signal
for limit in (0, 2, 1 << 20):
    if os.fork() == 0:
        try: resource.setrlimit(resource.RLIMIT_CORE, (limit, limit))
        except (OSError, ValueError): pass
        os.kill(os.getpid(), signal.SIGSEGV)
    print("crashed", os.wait()[1] & 127)
P
exit 0`)
	time.Sleep(500 * time.Millisecond)
	if n := strings.Count(j.log(), "crashed 11"); n != 3 {
		t.Errorf("%d of 3 crashed:\n%s", n, j.log())
	}
	if after := crashes(); after != before {
		t.Errorf("%d crashes in the job started the machine's crash handler", after-before)
	}
}

func TestSandboxFilesHiddenFromTheCountCountToo(t *testing.T) {
	for name, command := range map[string]string{
		"a folder that can't be opened": `mkdir /tmp/x; dd if=/dev/zero of=/tmp/x/big bs=1M count=200 2>/dev/null; chmod 000 /tmp/x`,
		"a deleted file that is open":   `exec 5>/tmp/big; rm /tmp/big; dd if=/dev/zero bs=1M count=200 >&5 2>/dev/null`,
		"a deleted file that is mapped": `python3 -c '
import mmap, os, time
f = open("/tmp/big", "w+b"); f.truncate(200 << 20); m = mmap.mmap(f.fileno(), 200 << 20); f.close(); os.unlink("/tmp/big")
for i in range(0, 200 << 20, 4096): m[i] = 1
time.sleep(60)' &`,
		"a deleted file that only a thread has open": `python3 -c '
import ctypes, os, time
libc = ctypes.CDLL(None)
fd = os.open("/tmp/big", os.O_RDWR | os.O_CREAT); os.unlink("/tmp/big")
for _ in range(200): os.write(fd, bytes(1 << 20))
# A thread (VM, FS, SIGHAND, THREAD, SYSVSEM) without CLONE_FILES keeps its own copy of the list. It runs C only: it shares
# the place where Python keeps what a thread has.
stack = ctypes.create_string_buffer(1 << 20)
top = ctypes.c_void_p((ctypes.addressof(stack) + len(stack)) & ~15)
print("thread", libc.clone(ctypes.cast(libc.sleep, ctypes.c_void_p), top, 0x100 | 0x200 | 0x800 | 0x10000 | 0x40000, ctypes.c_void_p(1000)), flush=True)
os.close(fd)
while True: time.sleep(1)' &`,
	} {
		t.Run(name, func(t *testing.T) {
			f := newFakeKrater(t)
			j := newHostJob(t, f)
			j.image(testImage(t, "tools")) // musl's clone refuses such a thread
			j.spec.Limits.DiskBytes = 64 << 20
			start := time.Now()
			j.run(command + "\nsleep 60; exit 0")
			if !strings.Contains(j.log(), "stopping the command: its files") || time.Since(start) > 50*time.Second {
				t.Errorf("after %s:\n%s", time.Since(start), j.log())
			}
		})
	}
}

// One job of a project fills the shared folder, or makes it one that nobody can count. The machine isn't unsafe, and no job
// is at fault for what another one may have done.
func TestSandboxASharedFolderIsNobodysFault(t *testing.T) {
	was := countPatience
	countPatience = 5 * time.Second
	defer func() { countPatience = was }()
	job := func() (*fakeKrater, *hostJob) {
		f := newFakeKrater(t)
		j := newHostJob(t, f)
		j.spec.Limits.SharedBytes = 64 << 20
		j.spec.Shared, j.spec.SharedScope = filepath.Join(j.folder, "shared"), "machine"
		if err := os.Mkdir(j.spec.Shared, 0o700); err != nil {
			t.Fatal(err)
		}
		return f, j
	}
	// Folders that nobody may open are counted all the same, and a link out of there changes nothing outside.
	f, j := job()
	outside := filepath.Join(j.folder, "outside")
	if err := errors.Join(os.Mkdir(outside, 0o500), os.Symlink(outside, filepath.Join(j.spec.Shared, "link"))); err != nil {
		t.Fatal(err)
	}
	if code := j.run(`mkdir -p $KRATER_SHARED_DIR/a/b; echo x > $KRATER_SHARED_DIR/a/b/c; chmod 000 $KRATER_SHARED_DIR/a/b $KRATER_SHARED_DIR/a $KRATER_SHARED_DIR; exit 0`); code != 0 {
		t.Errorf("the first job: %d", code)
	}
	j2f, j2 := job()
	j2.spec.Shared = j.spec.Shared
	if code := j2.run("ls $KRATER_SHARED_DIR/a/b; exit 0"); code != 0 || j2f.starts != 1 || !strings.Contains(j2.log(), "c\n") {
		t.Errorf("the job after it: %d, %d starts\n%s", code, j2f.starts, j2.log())
	}
	if info, err := os.Stat(outside); err != nil || info.Mode().Perm() != 0o500 {
		t.Errorf("a folder outside was changed: %v %v", info, err)
	}
	// Too deep to count, while a job runs beside it, and at the start.
	f, j = job()
	start := time.Now()
	if code := j.run(`python3 - <<'P'
import os, time
os.chdir(os.environ["KRATER_SHARED_DIR"])
for _ in range(2000): os.mkdir("d"); os.chdir("d")
time.sleep(60)
P`); code != ExitInterrupted || len(f.exitCodes) != 0 || !strings.Contains(j.log(), errShared.Error()) || time.Since(start) > 50*time.Second {
		t.Errorf("beside a folder too deep to count: %d, %v after %s\n%s", code, f.exitCodes, time.Since(start), j.log())
	}
	if code := j.run("true"); code != ExitShared || f.starts != 1 {
		t.Errorf("with a folder too deep to count: %d after %d starts", code, f.starts)
	}
	// Full: the job that is under its own limit isn't at fault, and its own files are not what is counted.
	f, j = job()
	if code := j.run(`dd if=/dev/zero of=$KRATER_SHARED_DIR/big bs=1M count=200 2>/dev/null; sleep 60`); code != ExitInterrupted || len(f.exitCodes) != 0 {
		t.Errorf("over the shared limit: %d, %v\n%s", code, f.exitCodes, j.log())
	}
	if code := j.run("true"); code != ExitShared || f.starts != 1 || f.sharedAsked != 1 {
		t.Errorf("with a full folder: %d after %d starts, asked %d times", code, f.starts, f.sharedAsked)
	}
	// Krater counted it a third time: the job ends there.
	f, j = job()
	f.sharedEnd = "The project's shared folder was over its limit 3 times in a row."
	if code := j.run(`dd if=/dev/zero of=$KRATER_SHARED_DIR/big bs=1M count=200 2>/dev/null; sleep 60`); code != 0 || len(f.exitCodes) != 1 || !strings.Contains(j.log(), f.sharedEnd) {
		t.Errorf("over the shared limit for the last time: %d, %v\n%s", code, f.exitCodes, j.log())
	}
	f, j = job()
	j.spec.Limits.DiskBytes = 32 << 20
	if code := j.run(`dd if=/dev/zero of=$KRATER_SHARED_DIR/big bs=1M count=48 2>/dev/null; sleep 25; exit 0`); code != 0 || len(f.exitCodes) != 1 || f.exitCodes[0] != 0 {
		t.Errorf("the shared folder counted against the job's own limit: %d, %v\n%s", code, f.exitCodes, j.log())
	}
}

// The count is slow, and the disk fills up meanwhile.
func TestADiskThatFillsUpIsNotKeptWaitingByTheCount(t *testing.T) {
	folder := t.TempDir()
	for _, dir := range []string{"data", "work"} {
		_ = os.Mkdir(filepath.Join(folder, dir), 0o700)
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(folder, &st); err != nil {
		t.Fatal(err)
	}
	stopped, killed := make(chan StopRequest, 1), make(chan bool, 1)
	fifo := filepath.Join(folder, "cgroup.procs") // the count waits here until the test lets it go on
	if err := syscall.Mkfifo(fifo, 0o600); err != nil {
		t.Fatal(err)
	}
	w := &diskWatch{limits: Limits{DiskBytes: 1, DiskReserve: 1 << 60}, folder: folder, box: cgroup(folder),
		stop: func(r StopRequest) { stopped <- r }, kill: func() { killed <- true }}
	if err := os.WriteFile(filepath.Join(folder, "data", "big"), make([]byte, 1<<20), 0o600); err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	defer close(done)
	start := time.Now()
	go w.run(done)
	var request StopRequest
	select {
	case request = <-stopped:
	case <-time.After(3 * time.Second):
		t.Fatal("no stop while the count hangs")
	}
	select {
	case <-killed:
	case <-time.After(3 * time.Second):
		t.Fatal("no kill while the count hangs")
	}
	if time.Since(start) > 3*time.Second || !request.Interrupted {
		t.Errorf("after %s: %+v", time.Since(start), request)
	}
	if err := os.WriteFile(fifo, nil, 0); err != nil {
		t.Fatal(err)
	}
	if why := request.Fault(); !strings.Contains(why, "its files take") {
		t.Errorf("the count says %q", why)
	}
}

func TestSandboxTheMachinesOwnNumbersStayWhole(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.image(testImage(t, "tools"))
	j.run(`cat /proc/sys/fs/aio-nr; gpg --version | head -1; gpg --batch --passphrase '' --quick-generate-key me default default never 2>&1 | grep -c "revocation certificate"
eval $(ssh-agent) >/dev/null; ssh-add -l; sleep 22
python3 - <<'P'
import ctypes, os, platform
libc = ctypes.CDLL(None, use_errno=True); context = ctypes.c_ulong(0)
r = libc.syscall({"aarch64": 0, "x86_64": 206}[platform.machine()], 128, ctypes.byref(context)); print("io_setup", r, os.strerror(ctypes.get_errno()))
P
echo to the end; exit 0`)
	for _, want := range []string{"gpg (GnuPG)", "\n1\n", "io_setup -1 Function not implemented", "to the end"} {
		if !strings.Contains(j.log(), want) {
			t.Errorf("the log lacks %q", want)
		}
	}
	j.wantExit(0)
	if t.Failed() {
		t.Log(j.log())
	}
}

func TestSandboxAProgramThatHidesItsFilesEndsItsJob(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.image(testImage(t, "tools"))
	j.run(`/unreadable-sleep 60; exit 0`) // nobody may read it, so the kernel keeps its files from all but root
	if !strings.Contains(j.log(), errHidden.Error()) || len(f.exitCodes) != 1 {
		t.Errorf("Krater got %v:\n%s", f.exitCodes, j.log())
	}
}

// A program whose first thread ended goes on in the others. The kernel keeps that thread's files from all but root, as it
// does for a moment with every program that ends, and nothing is hidden there.
const firstThreadEnds = `
import ctypes, mmap, os, platform, threading, time
def rest():
    time.sleep(25)
    print("to the end", flush=True)
    os._exit(0)
def first_ends():
    threading.Thread(target=rest).start()
    ctypes.CDLL(None).syscall({"aarch64": 93, "x86_64": 60}[platform.machine()], 0)
`

func TestSandboxAThreadThatEndedHidesNothing(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.image(testImage(t, "tools"))
	j.run("python3 - <<'P'" + firstThreadEnds + "first_ends()\nP")
	if !strings.Contains(j.log(), "to the end") || len(f.exitCodes) != 1 || f.exitCodes[0] != 0 {
		t.Errorf("Krater got %v:\n%s", f.exitCodes, j.log())
	}
	// What such a program keeps of a deleted file counts all the same.
	f = newFakeKrater(t)
	j = newHostJob(t, f)
	j.image(testImage(t, "tools"))
	j.spec.Limits.DiskBytes = 32 << 20
	j.run("python3 - <<'P'" + firstThreadEnds + `
path = os.environ["KRATER_OUTPUT_DIR"] + "/big"
with open(path, "wb") as f: f.write(b"x" * (48 << 20))
with open(path, "rb") as f: kept = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ)
os.remove(path)
first_ends()
P`)
	if !strings.Contains(j.log(), "its files take") {
		t.Errorf("Krater got %v:\n%s", f.exitCodes, j.log())
	}
}

// What the agent made is read back, so a limit that isn't there stops the job.
func TestSandboxNoLimitsNoJob(t *testing.T) {
	for file, value := range map[string]string{"memory.max": "max", "memory.swap.max": "max", "pids.max": "max", "cpu.max": "max"} {
		f := newFakeKrater(t)
		j := newHostJob(t, f)
		if err := j.cg.child("box").write(file, value); err != nil {
			t.Fatal(err)
		}
		if code := j.run("true"); code != ExitUnsafe || f.starts != 0 {
			t.Errorf("without %s sif-job ended with %d after %d starts", file, code, f.starts)
		}
	}
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.Limits.Processes = 0
	if code := j.run("true"); code != ExitUnsafe || f.starts != 0 {
		t.Errorf("with a limit missing in job.json sif-job ended with %d after %d starts", code, f.starts)
	}
}

// 44.30.0.3 is an internet address that says who asks. This machine reaches it by itself, as 44.31.0.1; through the relay
// a caller is 44.30.0.2.
func TestSandboxTheInternetSeesOnlyTheRelay(t *testing.T) {
	const site, relay = "44.31.0.1", "44.30.0.2"
	c, err := net.DialTimeout("tcp", "44.30.0.3:8000", 3*time.Second)
	if err != nil {
		t.Skip("no address echo: ", err)
	}
	said := make([]byte, 50)
	n, _ := c.Read(said)
	c.Close()
	if strings.TrimSpace(string(said[:n])) != site {
		t.Fatalf("this machine itself is seen as %q: the test proves nothing", said[:n])
	}
	j := newHostJob(t, newFakeKrater(t))
	j.run(`python3 - <<'P'
import socket
def ask(host, port=8000):
    try:
        with socket.create_connection((host, port), 5) as c: return c.recv(50).decode().strip()
    except OSError as e: return "refused"
print("tcp", ask("44.30.0.3")); print("by name", ask("echo.test")); print("dns", socket.gethostbyname("who.test"))
print("metadata by name", ask("metadata.test", 80)); print("site by name", ask("site.test", 8099))
# On the way to these the job's own rules answer at once. The relay, which refuses them too, would drop them in silence.
import time
def local(host, port):
    began = time.time()
    try: socket.create_connection((host, port), 4).close(); return "REACHED"
    except OSError as e: return "refused here" if time.time() - began < 0.5 else "refused later"
for host, port in [("10.0.0.1", 80), ("172.16.0.1", 80), ("192.168.1.1", 443), ("169.254.169.254", 80), ("168.63.129.16", 80),
        ("44.30.0.3", 25), ("44.30.0.2", 53), ("100.100.100.200", 80), ("10.88.0.2", 80)]:
    print("private", host, port, local(host, port))
print("resolv", open("/etc/resolv.conf").read().split())
links = [l.split(":")[0].strip() for l in open("/proc/net/dev") if ":" in l]
print("links", sorted(l for l in links if l in ("lo", "krater0") or l.startswith(("eth", "en", "wl", "kt", "tailscale"))))
P`)
	for _, want := range []string{"tcp " + relay, "by name " + relay, "dns " + relay, "metadata by name refused", "site by name refused",
		"resolv ['nameserver', '44.30.0.3']", "links ['krater0', 'lo']"} {
		if !strings.Contains(j.log(), want+"\n") {
			t.Errorf("the log lacks %q", want)
		}
	}
	if n := strings.Count(j.log(), " refused here\n"); n != 9 {
		t.Errorf("%d of 9 addresses are refused by the job's own rules", n)
	}
	if strings.Contains(j.log(), site) || t.Failed() {
		t.Errorf("log:\n%s", j.log())
	}
}

func TestSandboxWithoutTheRelayNothingStarts(t *testing.T) {
	f := newFakeKrater(t)
	j := newHostJob(t, f)
	j.spec.Relay.Endpoint = "10.88.0.2:9"
	if code := j.run("true"); code != ExitNoRelay || f.starts != 0 {
		t.Errorf("sif-job ended with %d after %d starts, want %d and none", code, f.starts, ExitNoRelay)
	}
	j = newHostJob(t, f)
	j.spec.Relay = RelaySpec{}
	if code := j.run("true"); code != ExitUnsafe || f.starts != 0 {
		t.Errorf("without a relay in job.json sif-job ended with %d after %d starts", code, f.starts)
	}
}

func TestSandboxOnePlaceAtTheRelayIsForOneJob(t *testing.T) {
	first, f := newHostJob(t, newFakeKrater(t)), newFakeKrater(t)
	first.box()
	second := newHostJob(t, f)
	if code := second.run("true"); code != ExitUnsafe || f.starts != 0 {
		t.Errorf("a second job with the same key ended with %d after %d starts", code, f.starts)
	}
	if err := os.Chmod(second.spec.Relay.KeyFile, 0o644); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(second.spec.Relay.KeyFile, 0o600)
	if _, err := openRelay(second.spec.Relay); err == nil || !strings.Contains(err.Error(), "others can read") {
		t.Errorf("a key that others can read: %v", err)
	}
}

// A rule that isn't there, or isn't what was set, stops the job. The stage runs the same check on what the kernel has.
func TestSandboxAMissingRuleStopsTheJob(t *testing.T) {
	if os.Getenv("KRATER_TEST_SIF") == "" {
		t.Skip("KRATER_TEST_SIF isn't set")
	}
	for name, alter := range map[string]func(string) string{
		"no network is blocked": func(s string) string { return strings.ReplaceAll(s, " reject with", " accept #") },
		"the output is let through": func(s string) string {
			return strings.ReplaceAll(s, "hook output priority 0; policy drop", "hook output priority 0; policy accept")
		},
		"no rules at all": func(string) string { return "flush ruleset\n" },
	} {
		host, err := hostNetworks()
		if err != nil {
			t.Fatal(err)
		}
		plan, err := planNetwork(host, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		stage := exec.Command("/proc/self/exe", "test-rules")
		stage.SysProcAttr = &syscall.SysProcAttr{Cloneflags: syscall.CLONE_NEWUSER | syscall.CLONE_NEWNET,
			UidMappings: []syscall.SysProcIDMap{{ContainerID: os.Getuid(), HostID: os.Getuid(), Size: 1}},
			GidMappings: []syscall.SysProcIDMap{{ContainerID: os.Getgid(), HostID: os.Getgid(), Size: 1}},
			AmbientCaps: []uintptr{capNetAdmin}}
		for want, script := range map[string]string{"": plan.script(), "aren't what was set": alter(plan.script())} {
			cmd := *stage
			data, _ := json.Marshal([]any{plan, script})
			cmd.Stdin = bytes.NewReader(data)
			out, err := cmd.CombinedOutput()
			if (want == "") != (err == nil) || !strings.Contains(string(out), want) {
				t.Errorf("%s: %v %s", name, err, out)
			}
		}
	}
}

func TestTheRightsOfTheCommandAreRead(t *testing.T) {
	status := map[string]string{"CapInh": "0000000000000000", "CapPrm": "0000000000000000", "CapEff": "0000000000000000",
		"CapAmb": "0000000000000000", "NoNewPrivs": "1", "Seccomp": "2"}
	file := func(s map[string]string) string {
		var b strings.Builder
		for k, v := range s {
			fmt.Fprintf(&b, "%s:\t%s\n", k, v)
		}
		return b.String()
	}
	const limits = "Limit                     Soft Limit           Hard Limit           Units     \nMax core file size        1                    1                    bytes     \n"
	if wrong := checkProcessFiles(file(status), limits); len(wrong) > 0 {
		t.Errorf("sound rights are refused: %v", wrong)
	}
	for field, bad := range map[string]string{"CapInh": "0000000000001000", "CapPrm": "0000000000000001", "CapEff": "000001ffffffffff",
		"CapAmb": "0000000000200000", "NoNewPrivs": "0", "Seccomp": "0"} {
		for _, value := range []string{bad, ""} {
			old := status[field]
			status[field] = value
			if len(checkProcessFiles(file(status), limits)) != 1 {
				t.Errorf("%s: %q isn't refused", field, value)
			}
			status[field] = old
		}
	}
	for _, core := range []string{"0                    0", "0                    1", "1                    unlimited", "10                   10"} {
		if len(checkProcessFiles(file(status), strings.Replace(limits, "1                    1", core, 1))) != 1 {
			t.Errorf("a core limit of %q isn't refused", core)
		}
	}
}

func TestTheRightsOfEachThreadAreRead(t *testing.T) {
	process := t.TempDir()
	const sound = "CapInh:\t0\nCapPrm:\t0\nCapEff:\t0\nCapAmb:\t0\nNoNewPrivs:\t1\nSeccomp:\t"
	for name, text := range map[string]string{"limits": "Max core file size        1                    1                    bytes\n",
		"status": sound + "2\n", "task/1/status": sound + "2\n", "task/2/status": sound + "2\n"} {
		path := filepath.Join(process, name)
		if err := errors.Join(os.MkdirAll(filepath.Dir(path), 0o700), os.WriteFile(path, []byte(text), 0o600)); err != nil {
			t.Fatal(err)
		}
	}
	if wrong := checkProcess(process); len(wrong) > 0 {
		t.Errorf("sound threads are refused: %v", wrong)
	}
	if err := os.WriteFile(filepath.Join(process, "task/2/status"), []byte(sound+"0\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if len(checkProcess(process)) != 1 {
		t.Error("a second thread without the filter isn't refused")
	}
	if len(checkProcess(t.TempDir())) == 0 {
		t.Error("a process that can't be read isn't refused")
	}
}

func TestFilesOfTheHostAreSeen(t *testing.T) {
	for _, c := range []struct {
		fd     int
		target string
		bad    bool
	}{{0, "/dev/null", false}, {1, "pipe:[1]", false}, {3, "/dev/null", true}, {5, "socket:[1]", true}, {0, "/dev/pts/0", true},
		{2, "/dev/tty1", true}, {1, "/dev/console", true}} {
		if (foreignFile(c.fd, c.target) != "") != c.bad {
			t.Errorf("%d %s: %q", c.fd, c.target, foreignFile(c.fd, c.target))
		}
	}
}

// The guard outside a sandbox, with a file too many: it must miss everything that it looks for.
func TestSandboxTheGuardAloneRefusesTheMachineItself(t *testing.T) {
	newHostJob(t, newFakeKrater(t))
	listeners, err := listenOnHost()
	if err != nil {
		t.Fatal(err)
	}
	defer listeners.Close()
	order, _ := json.Marshal(guardOrder{Nonce: "n", Command: "echo RAN", HostNamespaces: namespaces("self"), Listeners: listeners.Addresses,
		Devices: []string{"/dev/nvidia7"}, Shared: true})
	extra, err := os.Open("/etc/hosts")
	if err != nil {
		t.Fatal(err)
	}
	defer extra.Close()
	cmd := exec.Command("/proc/self/exe", "guard")
	cmd.Stdin, cmd.ExtraFiles = bytes.NewReader(order), []*os.File{extra}
	out, err := cmd.CombinedOutput()
	if exitCode(err) != ExitUnsafe || strings.Contains(string(out), "RAN") {
		t.Errorf("the guard ended with %v", err)
	}
	for _, want := range []string{"files of the host are open", "a crash could start", "machine's name is visible", "in the first process, ", "path of the job's cgroup", "io_setup", "prctl (hiding", "unshare (user namespace)",
		"ptrace", "clone3", "setrlimit (core dumps)", "a netlink socket pair", "user namespace is", "pid namespace is", "ipc namespace is",
		"net namespace is", "mnt namespace is", "uts namespace is", "something is mounted on", "shared folder isn't there",
		"scripts aren't hidden", "device files are there", "/dev/kmsg is visible", "the network link ", "addresses of the machine answer"} {
		if !strings.Contains(string(out), want) {
			t.Errorf("it doesn't say %q", want)
		}
	}
	if t.Failed() {
		t.Logf("%s", out)
	}
}

func TestTheJobsLogSaysWhenTheInternetIsAway(t *testing.T) {
	was := relayPatience
	relayPatience = 500 * time.Millisecond
	defer func() { relayPatience = was }()
	pair := func() (int, int) {
		p, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
		if err != nil {
			t.Fatal(err)
		}
		return p[0], p[1]
	}
	inner, job := pair()
	outer, relay := pair()
	defer syscall.Close(job)
	defer syscall.Close(relay)
	said := make(chan string, 10)
	link := startTunnel(inner, outer, func(s string) { said <- s }, nil)
	defer link.Close()
	expect := func(want string) {
		t.Helper()
		select {
		case s := <-said:
			if !strings.Contains(s, want) {
				t.Errorf("the log says %q, not %q", s, want)
			}
		case <-time.After(5 * time.Second):
			t.Errorf("the log doesn't say %q", want)
		}
	}
	buf := make([]byte, 2000)
	_, _ = syscall.Write(job, []byte{handshakeAsked, 0, 0, 0})
	if n, err := syscall.Read(relay, buf); err != nil || n != 4 || buf[0] != handshakeAsked {
		t.Fatalf("the relay got %v, %v", buf[:max(n, 0)], err)
	}
	expect("isn't available")
	_, _ = syscall.Write(relay, []byte{handshakeAnswered, 0, 0, 0})
	expect("available to this job again")
	if n, err := syscall.Read(job, buf); err != nil || n != 4 || buf[0] != handshakeAnswered {
		t.Fatalf("the job got %v, %v", buf[:max(n, 0)], err)
	}
}

func TestALinkGoesToTheRelaysOtherServerWhenOneIsAway(t *testing.T) {
	was, wasServer := relayPatience, serverPatience
	relayPatience, serverPatience = 20*time.Second, 300*time.Millisecond
	defer func() { relayPatience, serverPatience = was, wasServer }()
	pair := func() (int, int) {
		p, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
		if err != nil {
			t.Fatal(err)
		}
		_ = syscall.SetsockoptTimeval(p[1], syscall.SOL_SOCKET, syscall.SO_RCVTIMEO, &syscall.Timeval{Sec: 5})
		return p[0], p[1]
	}
	inner, job := pair()
	defer syscall.Close(job)
	var servers, relays []int
	for range 3 {
		ours, theirs := pair()
		defer syscall.Close(theirs)
		servers, relays = append(servers, ours), append(relays, theirs)
	}
	said := make(chan string, 10)
	link, err := startRelayTunnel(inner, servers, func(s string) { said <- s }, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer link.Close()
	for word, fine := range map[string]bool{useServerWord + " 3": false, useServerWord: false, useServerWord + " x": false,
		goodServersWord + " 0 9": false, useServerWord + " 0": true, goodServersWord + " 0 2": true} { // 1 refused the job
		if ok, err := link.heardOfServers(word); !ok || (err == nil) != fine {
			t.Errorf("%q: %v, %v", word, ok, err)
		}
	}
	if ok, err := link.heardOfServers(noRelayWord); ok || err != nil {
		t.Errorf("another word of the stage was taken for one about servers: %v", err)
	}
	link.mayUse([]int{0, 2})
	buf := make([]byte, 2000)
	arrives := func(at int, what byte) {
		t.Helper()
		if n, err := syscall.Read(relays[at], buf); err != nil || n != 4 || buf[0] != what {
			t.Fatalf("server %d got %v, %v", at, buf[:max(n, 0)], err)
		}
	}
	_, _ = syscall.Write(job, []byte{4, 0, 0, 0})
	arrives(0, 4)
	_, _ = syscall.Write(job, []byte{handshakeAsked, 0, 0, 0})
	arrives(0, handshakeAsked)
	for end := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		link.using.Lock()
		now := link.current
		link.using.Unlock()
		if now == 2 {
			break
		}
		if now == 1 || time.Now().After(end) {
			t.Fatalf("the link goes to server %d", now)
		}
	}
	_, _ = syscall.Write(job, []byte{handshakeAsked, 0, 0, 0})
	arrives(2, handshakeAsked)
	_, _ = syscall.Write(relays[2], []byte{handshakeAnswered, 0, 0, 0})
	select {
	case s := <-said:
		if !strings.Contains(s, "by another way") {
			t.Errorf("the log says %q", s)
		}
	case <-time.After(5 * time.Second):
		t.Error("the job's log doesn't say that connections ended")
	}
	// The relay asked for a handshake itself, and data comes: the server is there, though nobody answered the job's.
	_, _ = syscall.Write(job, []byte{handshakeAsked, 0, 0, 0})
	arrives(2, handshakeAsked)
	_, _ = syscall.Write(relays[2], []byte{linkData, 0, 0, 0})
	time.Sleep(1500 * time.Millisecond)
	if link.using.Lock(); link.current != 2 {
		t.Errorf("the link left a server that works for server %d", link.current)
	}
	link.using.Unlock()
}

func TestAJobSendsNoMorePacketsThanItsShare(t *testing.T) {
	inner, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	outer, err := syscall.Socketpair(syscall.AF_UNIX, syscall.SOCK_DGRAM, 0)
	if err != nil {
		t.Fatal(err)
	}
	link := startTunnel(inner[0], outer[0], func(string) {}, nil)
	go func() {
		for {
			if _, err := syscall.Write(inner[1], []byte{4}); err != nil && !errors.Is(err, syscall.EINTR) {
				return
			}
		}
	}()
	buf, got := make([]byte, 100), 0
	start := time.Now()
	for time.Since(start) < 2*time.Second {
		if n, err := syscall.Read(outer[1], buf); err == nil && n > 0 {
			got++
		}
	}
	rate := float64(got) / time.Since(start).Seconds()
	if rate > jobPackets*1.1 || rate < jobPackets/20 {
		t.Errorf("%.0f packets a second went through, and the limit is %d", rate, jobPackets)
	}
	go func() {
		for {
			if n, _ := syscall.Read(outer[1], buf); n <= 0 {
				return
			}
		}
	}()
	link.Close()
	syscall.Close(inner[1])
	syscall.Close(outer[1])
}

func TestOnlyTheGuardsOwnVerdictCounts(t *testing.T) {
	for said, fine := range map[string]bool{
		"krater-guard n1 ok\nout":           true,
		"krater-guard n1 refused: x\nout":   false,
		"krater-guard n2 ok\nout":           false, // another start's
		"krater-guard  ok\nout":             false,
		"ok\nkrater-guard n1 ok\nout":       false, // something spoke first
		"KRATER-GUARD n1 ok\nout":           false,
		strings.Repeat("y", 70<<10) + "out": false, // no line at all: it must not fill the memory
	} {
		var out bytes.Buffer
		w := &verdictWriter{out: &out, nonce: "n1", verdict: make(chan error, 1)}
		for _, part := range strings.SplitAfter(said, " ") {
			if n, err := w.Write([]byte(part)); n != len(part) || err != nil {
				t.Fatalf("%d, %v", n, err)
			}
		}
		if err := <-w.verdict; (err == nil) != fine {
			t.Errorf("%.40q: %v", said, err)
		}
		if got := out.String(); (got == "out") != fine || (!fine && got != "") {
			t.Errorf("%.40q: the job's log got %.40q", said, got)
		}
	}
}

// The watch says that the folder was the reason, so that Krater counts it.
func TestASharedFolderOverItsLimitIsSaidToBeTheReason(t *testing.T) {
	folder, shared := t.TempDir(), t.TempDir()
	for _, dir := range []string{"data", "work"} {
		_ = os.Mkdir(filepath.Join(folder, dir), 0o700)
	}
	if err := errors.Join(os.WriteFile(filepath.Join(folder, "cgroup.procs"), nil, 0o600),
		os.WriteFile(filepath.Join(shared, "big"), make([]byte, 2<<20), 0o600)); err != nil {
		t.Fatal(err)
	}
	stopped, done := make(chan StopRequest, 1), make(chan struct{})
	defer close(done)
	watch := &diskWatch{limits: Limits{DiskBytes: 1 << 40, SharedBytes: 1 << 20}, folder: folder, shared: shared,
		box: cgroup(folder), stop: func(req StopRequest) { stopped <- req }, kill: func() {}}
	go watch.run(done)
	select {
	case req := <-stopped:
		if !req.Interrupted || !req.Shared || !strings.Contains(req.Why, errShared.Error()) {
			t.Errorf("%+v", req)
		}
	case <-time.After(40 * time.Second):
		t.Error("it went on")
	}
}
