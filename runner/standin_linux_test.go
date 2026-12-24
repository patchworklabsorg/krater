package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// TestStandInKrater is no test: with KRATER_STANDIN set it is a Krater for test-setup.sh, with real certificates, that
// is driven by files in that folder. `jobs/<id>` holds a job's command, `stop` the ids to stop. It writes `polls`, one
// report in a line, and `objects/`, what the runners stored.
func TestStandInKrater(t *testing.T) {
	dir := os.Getenv("KRATER_STANDIN")
	if dir == "" {
		t.Skip("for test-setup.sh only")
	}
	url := os.Getenv("KRATER_STANDIN_URL")
	read := func(name string) string {
		data, err := os.ReadFile(name)
		if err != nil {
			t.Fatal(err)
		}
		return string(data)
	}
	f := &fakeKrater{t: t, token: jobToken, partBytes: 64 << 20, objects: map[string][]byte{}, multipart: map[string]map[int][]byte{}, syncSeconds: 1,
		server: &httptest.Server{URL: url}}
	k := newPollKrater(t)
	k.runner, k.image = read(os.Getenv("KRATER_STANDIN_RUNNER")), read(os.Getenv("KRATER_TEST_SIF"))
	poll := k.Config.Handler
	k.set(func() { k.answer.PollSeconds = 5 })
	t.Fatal(http.ListenAndServeTLS(os.Getenv("KRATER_STANDIN_LISTEN"), filepath.Join(dir, "cert.pem"), filepath.Join(dir, "key.pem"),
		http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			switch r.URL.Path {
			case "/partner/v1/poll":
				var jobs []assignment
				files, _ := os.ReadDir(filepath.Join(dir, "jobs"))
				for _, file := range files {
					command, err := os.ReadFile(filepath.Join(dir, "jobs", file.Name()))
					if err != nil {
						continue
					}
					gpu := 0
					if strings.HasPrefix(file.Name(), "8") { // so that it can run beside another one
						gpu = 1
					}
					job := k.job(file.Name(), gpu)
					job.DiskGB, job.Env["KRATER_RUNNER_URL"], job.SIF.URL = 1, url, url+"/sif"
					jobs = append(jobs, job)
					f.mu.Lock()
					f.command = string(command)
					f.mu.Unlock()
				}
				stop, _ := os.ReadFile(filepath.Join(dir, "stop"))
				k.set(func() {
					k.answer.Jobs, k.answer.Stop = jobs, strings.Fields(string(stop))
					k.answer.StopBy = time.Now().Add(8 * time.Hour).Format(time.RFC3339)
				})
				poll.ServeHTTP(w, r)
				if len(k.seen()) == 0 { // a poll that was refused
					return
				}
				line, _ := json.Marshal(k.last())
				out, err := os.OpenFile(filepath.Join(dir, "polls"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
				if err != nil {
					t.Error(err)
					return
				}
				_, _ = out.Write(append(line, '\n'))
				out.Close()
			case "/runner/v1/krater-runner", "/sif", "/partner/v1/token":
				poll.ServeHTTP(w, r)
			default:
				f.handle(w, r)
				f.mu.Lock()
				defer f.mu.Unlock()
				if _, err := os.Stat(filepath.Join(dir, "forget")); err == nil {
					_ = os.Remove(filepath.Join(dir, "forget"))
					clear(f.objects)
				}
				for name, data := range f.objects {
					path := filepath.Join(dir, "objects", name)
					_ = os.MkdirAll(filepath.Dir(path), 0o755)
					_ = os.WriteFile(path, data, 0o644)
				}
			}
		})))
}
