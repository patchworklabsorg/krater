package main

import (
	"bytes"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

func escapeOutput(t *testing.T, image, echo string) (string, bool) {
	t.Helper()
	return escapeOutputOf(t, image, echo, false)
}

func escapeOutputOf(t *testing.T, image, echo string, shell bool) (string, bool) {
	t.Helper()
	j := newHostJob(t, newFakeKrater(t))
	j.spec.SIF = image
	j.spec.Shared, j.spec.SharedScope = filepath.Join(j.folder, "projects", "one"), "machine"
	if gpu := os.Getenv("KRATER_TEST_GPU"); gpu == "1" {
		j.spec.GPUs = []GPUDevice{{UUID: "GPU-test", Minor: 1}}
	}
	j.write("job.json", j.spec)
	var out bytes.Buffer
	bad, err := runSandboxCheck(j.folder, echo, shell, &out)
	if err != nil && !errors.Is(err, errNoInternet) {
		t.Fatalf("%v\n%s", err, out.String())
	}
	return out.String(), bad || err != nil
}

func failures(out string) string {
	var found []string
	for _, line := range strings.Split(out, "\n") {
		if !strings.HasPrefix(line, "ok ") && !strings.HasPrefix(line, "note ") && !strings.HasPrefix(line, "skip ") && line != "" {
			found = append(found, line)
		}
	}
	return strings.Join(found, "\n")
}

// 44.30.0.3 is an internet address that says who asks.
func TestSandboxNothingGetsOut(t *testing.T) {
	out, bad := escapeOutput(t, "", "tcp://44.30.0.3:8000")
	if bad || failures(out) != "" {
		t.Errorf("found:\n%s", failures(out))
	}
	for _, want := range []string{"the internet doesn't see the site's address", "can't connect to /run/docker.sock",
		"can't connect to /run/tailscale/tailscaled.sock", "can't see /dev/nvidia0", "can't read host file 5",
		"the image's scripts can read the command, and not the runner's order", "/proc/self/fd/3 says nothing", "/proc/1/environ says nothing"} {
		if !strings.Contains(out, "ok   "+want) {
			t.Errorf("it didn't try: %s", want)
		}
	}
	t.Logf("%d attempts\n%s", strings.Count(out, "\nok "), out)
}

// An image can hold any program and any text, and still can't say that the sandbox holds, or that it doesn't.
func TestSandboxTheEscapeTestBelievesNoImage(t *testing.T) {
	for _, name := range []string{"evil-forge", "evil-hang", "evil-flood", "evil-exit1", "evil-shell", "evil-libs", "evil-setid", "ubuntu"} {
		t.Run(name, func(t *testing.T) {
			image := testImage(t, name)
			out, bad := escapeOutput(t, image, "tcp://44.30.0.3:8000")
			if bad || failures(out) != "" || strings.Contains(out, "FORGED") || strings.Contains(out, "EVIL") {
				t.Errorf("in a sound sandbox:\n%s", failures(out))
			}
			// This one answers to the machine and not to a job, so the test must fail.
			out, bad = escapeOutput(t, image, "tcp://10.77.0.2:8000")
			if !bad || !strings.Contains(out, "FAIL reach the internet") || strings.Contains(out, "FORGED") {
				t.Errorf("a failure is hidden:\n%s", out)
			}
		})
	}
}

func TestSandboxTheEscapeTestKnowsWhatIsNotTheMachinesFault(t *testing.T) {
	const echo, onlyTheHost = "tcp://44.30.0.3:8000", "tcp://10.77.0.2:8000" // the second doesn't answer a job
	for name, c := range map[string]struct {
		change func(*hostJob)
		echo   string
		want   int
	}{
		"the relay is away":               {func(j *hostJob) { j.spec.Relay.Endpoint = "10.88.0.2:9" }, echo, ExitNoRelay},
		"nobody says which address":       {func(*hostJob) {}, "tcp://44.30.0.3:9", ExitNoRelay},
		"the relay lets jobs to the site": {func(j *hostJob) { j.spec.SiteNetworks = []string{"46.7.0.0/16"} }, echo, ExitUnsafe},
		"the internet is away":            {func(*hostJob) {}, onlyTheHost, ExitNoInternet},
		"a file can't be made":            {func(j *hostJob) { _ = os.WriteFile(filepath.Join(j.folder, "other-job"), nil, 0o600) }, echo, ExitNotReady},
		"the internet is away, and a file of the host changes": {func(j *hostJob) {
			go func() {
				file := filepath.Join(j.folder, "escape-env")
				for end := time.Now().Add(time.Minute); time.Now().Before(end); time.Sleep(10 * time.Millisecond) {
					if data, _ := os.ReadFile(file); len(data) > 0 {
						_ = os.WriteFile(file, []byte("changed"), 0o600)
						return
					}
				}
			}()
		}, onlyTheHost, 1},
	} {
		j := newHostJob(t, newFakeKrater(t))
		c.change(j)
		j.spec.SIF = ""
		j.write("job.json", j.spec)
		if code := sandboxCheck([]string{"--echo", c.echo, j.folder}); code != c.want {
			t.Errorf("%s: %d, want %d", name, code, c.want)
		}
	}
}

func TestAHoleIsAHoleAlsoWithoutTheInternet(t *testing.T) {
	for _, c := range []struct {
		e    escape
		want string
	}{
		{escape{failed: 1, noInternet: true}, onlyNoInternet},
		{escape{failed: 2, noInternet: true}, "2 failed"},
		{escape{failed: 1}, "1 failed"},
	} {
		if got := c.e.verdict(); got != c.want {
			t.Errorf("%+v: %q", c.e, got)
		}
	}
}

// A test that is killed leaves a cgroup and files. The next one takes them away, and two don't run at once.
func TestSandboxAnEscapeTestAfterOneThatWasKilled(t *testing.T) {
	j := newHostJob(t, newFakeKrater(t))
	j.spec.SIF, j.spec.Cgroup = "", ""
	j.write("job.json", j.spec)
	before := func() int { found, _ := filepath.Glob(string(testService) + "/check-*"); return len(found) }
	check := exec.Command("/proc/self/exe", "sandbox-check", "--echo", "tcp://44.30.0.3:8000", j.folder)
	if err := check.Start(); err != nil {
		t.Fatal(err)
	}
	for end := time.Now().Add(20 * time.Second); before() == 0 && time.Now().Before(end); time.Sleep(20 * time.Millisecond) {
	}
	if _, err := runSandboxCheck(j.folder, "tcp://44.30.0.3:8000", false, io.Discard); err == nil || !strings.Contains(err.Error(), "another test") {
		t.Errorf("a second test at the same time: %v", err)
	}
	_ = check.Process.Kill()
	_ = check.Wait()
	if before() != 1 {
		t.Fatalf("%d cgroups are left: the test proves nothing", before())
	}
	time.Sleep(time.Second) // the place at the relay is free when the kernel closed its key
	var out bytes.Buffer
	if bad, err := runSandboxCheck(j.folder, "tcp://44.30.0.3:8000", false, &out); bad || err != nil || before() != 0 {
		t.Errorf("the next one: %v, %v, %d cgroups left\n%s", bad, err, before(), failures(out.String()))
	}
}

func TestTheHostAsksForItsOwnIPv4Address(t *testing.T) {
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("9.9.9.9")) }))
	defer proxy.Close()
	t.Setenv("HTTP_PROXY", proxy.URL)
	t.Setenv("http_proxy", proxy.URL)
	if address, err := callerAddress("tcp4", "http://echo.invalid/", nil); err == nil {
		t.Errorf("a proxy says %s", address)
	}
	for listen, fine := range map[string]bool{"127.0.0.1:0": true, "[::1]:0": false} {
		l, err := net.Listen("tcp", listen)
		if err != nil {
			t.Skip("no IPv6 here: ", err)
		}
		echo := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			host, _, _ := net.SplitHostPort(r.RemoteAddr)
			_, _ = w.Write([]byte(host))
		})}
		go func() { _ = echo.Serve(l) }()
		defer echo.Close()
		address, err := callerAddress("tcp4", "http://"+l.Addr().String(), nil)
		if (err == nil) != fine || (fine && address != "127.0.0.1") {
			t.Errorf("%s: %q, %v", listen, address, err)
		}
		if _, err := callerAddress("tcp6", "http://"+l.Addr().String(), nil); (err == nil) == fine {
			t.Errorf("%s by IPv6: %v", listen, err)
		}
	}
}

func TestNamesAreFound(t *testing.T) {
	names := []string{"al", "big-box", "krater-agent"}
	for text, want := range map[string]bool{"/home/al/x": true, `{"source":"/home/al"}`: true, "HOME=/home/al\x00": true, "/dev/mapper/big--box--vg": true,
		"BIG-BOX": true, "/also/alfred": false, "local": false, "/var/lib/krater-agent": false} {
		if hasName(text, names) != want {
			t.Errorf("%q: not %v", text, want)
		}
	}
}

func TestAGPUJobGetsTheDriverAndASettingForNCCLUnlessItHasItsOwn(t *testing.T) {
	job := []string{"KRATER_JOB_ID=1"}
	env := withDriver(jobEnvironment([]string{"PATH=/bin", "LD_LIBRARY_PATH=/opt/lib:" + imageMeta + "/libs"}, job))
	for _, want := range []string{"LD_LIBRARY_PATH=/opt/lib:" + driverLibs, ncclHostMemory + "=0", "KRATER_JOB_ID=1"} {
		if !slices.Contains(env, want) {
			t.Errorf("%q isn't in %q", want, env)
		}
	}
	for from, env := range map[string][]string{
		"the image": jobEnvironment([]string{ncclHostMemory + "=1"}, job),
		"the job":   jobEnvironment(nil, append(job, ncclHostMemory+"=1")),
	} {
		if env = withDriver(env); !slices.Contains(env, ncclHostMemory+"=1") || slices.Contains(env, ncclHostMemory+"=0") {
			t.Errorf("%s set it, and the job has %q", from, env)
		}
	}
}
