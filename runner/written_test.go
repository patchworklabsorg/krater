package main

import (
	"errors"
	"math/rand/v2"
	"os"
	"path/filepath"
	"testing"
)

const thirdJob = "77777777-7777-4777-8777-777777777777"

// wrote says what the job's own folder holds, in GB, and takes the difference off the free disk.
func (h *fakeHost) wrote(id string, gb int64) {
	h.set(func() {
		h.free -= gb<<30 - h.used[id+"/data"]
		h.used[id+"/data"] = gb << 30
	})
}

func ownFolders(t *testing.T, a *Agent, id string) {
	t.Helper()
	for _, name := range []string{"data", "work"} {
		if err := os.MkdirAll(filepath.Join(a.State, "jobs", id, name), 0o700); err != nil {
			t.Fatal(err)
		}
	}
}

func TestWhatAJobHasWrittenIsOffTheFreeDiskOnce(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 150 << 30, used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 0
	job := k.job(job1, 0)
	job.DiskGB = 64
	running(t, a, k, h, job)
	ownFolders(t, a, job1)
	free := func(what string, want int64) {
		t.Helper()
		if got := reported(a).FreeGB; got != want {
			t.Errorf("%s: %d GB free, not %d", what, got, want)
		}
	}
	free("at the start", 150-20-64)
	h.wrote(job1, 40)
	free("before a count", 150-20-64-40)
	a.countWritten()
	free("after it", 150-20-64)
	h.wrote(job1, 50)
	free("it wrote more", 150-20-64-10)
	h.wrote(job1, 5)
	free("it deleted files, and may write them again", 150-20-64)
	a.countWritten()
	free("after the next count", 150-20-64)
	h.wrote(job1, 80)
	a.countWritten()
	free("over its disk", 150-20-80)

	h.wrote(job1, 40)
	a.countWritten()
	a.mu.Lock()
	a.ahead.coming = "x"
	a.mu.Unlock()
	free("while a model comes", 150-20-64-40)
	a.mu.Lock()
	a.ahead.coming = ""
	a.mu.Unlock()
	_ = os.RemoveAll(filepath.Join(a.State, "jobs", job1, "work"))
	a.countWritten()
	free("its files can't be counted", 150-20-64-40)
}

// A job deletes files after the count and another one comes for the room: it gets only what isn't the first job's.
func TestDeletedFilesArentPromisedToAnotherJob(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 120 << 30, used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 0
	job := k.job(job1, 0)
	job.DiskGB = 64
	running(t, a, k, h, job)
	ownFolders(t, a, job1)
	h.wrote(job1, 60)
	a.countWritten()
	h.wrote(job1, 0)
	second := k.job(job2, 1)
	second.DiskGB = 37 // 36 are free beside the first job's 64
	k.set(func() { k.answer.Jobs = []assignment{second} })
	a.pollAll()
	until(t, "it is given back", func() bool {
		return h.process(job2) == nil && len(a.held(nil)) == 2 && (a.held(nil)[0].gone || a.held(nil)[1].gone)
	})
	third := k.job(thirdJob, 1)
	third.DiskGB = 36
	h.wrote(job1, 60)
	a.countWritten()
	running(t, a, k, h, third) // without the count there would be nothing for it
}

// Whatever the jobs and downloads do between two counts, spare never promises what a job here may still write. The
// other side is worked out from what each has now, which the agent can't know.
func TestSpareIsNeverMoreThanWhatIsReallyLeft(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 50
	h.images = a.images.Dir
	ids, projects := []string{job1, job2, thirdJob}, []string{project1, otherProject, project1}
	image := func(i int) string { return sha(ids[i]) }
	better := 0
	for seed := range uint64(60) {
		r := rand.New(rand.NewPCG(seed, 1))
		gb := func(most int64) int64 { return r.Int64N(most+1) << 30 }
		h.set(func() { h.free, h.used = 1000<<30, map[string]int64{} })
		jobs, trail := map[int]*agentJob{}, []string{}
		for _, id := range ids {
			ownFolders(t, a, id)
			_ = os.Remove(filepath.Join(a.images.Dir, sha(id)+".sif"))
		}
		a.mu.Lock()
		a.jobs = map[string]*agentJob{}
		a.forgetWritten()
		a.mu.Unlock()
		for range 80 {
			i := r.IntN(len(ids))
			j, file := jobs[i], filepath.Join(a.images.Dir, image(i)+".sif")
			step := ""
			switch what := r.IntN(8); {
			case what == 0:
				a.countWritten()
				step = "count"
			case j == nil && what < 4: // it comes
				j = &agentJob{ID: ids[i], Project: projects[i], machine: a.machines[0], phase: phaseStarting, disk: 10<<30 + gb(60)}
				j.sif.SHA256, j.sif.Bytes = image(i), 8<<30
				jobs[i] = j
				a.images.hold(j.sif.SHA256, 1)
				a.mu.Lock()
				a.jobs[j.ID] = j
				a.mu.Unlock()
				step = "comes"
			case j != nil && j.phase == phaseStarting: // its image, in parts, and then it runs
				size := int64(0)
				if info, err := os.Stat(file); err == nil {
					size = info.Size()
				}
				if size < j.sif.Bytes {
					if err := errors.Join(os.WriteFile(file, nil, 0o600), os.Truncate(file, min(size+4<<30, j.sif.Bytes))); err != nil {
						t.Fatal(err)
					}
					step = "image"
					break
				}
				a.mu.Lock()
				j.phase = phaseRunning
				a.mu.Unlock()
				step = "runs"
			case j != nil && what < 5: // it writes and deletes
				h.wrote(j.ID, min(gb(70), j.disk)>>30)
				step = "writes"
			case j != nil && what == 5: // in its project's folder too
				used := gb(50)
				h.set(func() { h.free -= used - h.used[j.Project]; h.used[j.Project] = used })
				step = "shares"
			case j != nil && what == 6: // it ends
				h.wrote(j.ID, 0)
				a.finished(j)
				a.images.hold(j.sif.SHA256, -1)
				delete(jobs, i)
				step = "ends"
			default:
				continue
			}
			trail = append(trail, step+" "+ids[i][:1])
			a.mu.Lock()
			spare, err := a.spare()
			count := a.written.used
			a.written.used = nil
			plain, _ := a.spare()
			a.written.used = count
			a.mu.Unlock()
			left, _ := h.Free("")
			left -= a.Config.ReserveDiskGB << 30
			shared, needs := map[string]bool{}, map[string]int64{}
			for _, j := range jobs {
				left -= j.disk - h.used[j.ID+"/data"]
				if !shared[j.Project] {
					shared[j.Project] = true
					left -= a.Config.SharedGB<<30 - h.used[j.Project]
				}
				needs[j.sif.SHA256] = j.sif.Bytes
			}
			left += a.images.spare(needs)
			if err != nil || spare > left || spare < plain {
				t.Fatalf("seed %d: %d GB are promised, %d are left, %d without a count: %v, %v", seed, spare>>30, left>>30, plain>>30, trail, err)
			}
			better += btoi(spare > plain)
		}
		for i, j := range jobs {
			a.finished(j)
			a.images.hold(j.sif.SHA256, -1)
			delete(jobs, i)
		}
	}
	if better < 500 {
		t.Errorf("only %d times more than without a count", better)
	}
	a.mu.Lock()
	a.jobs = map[string]*agentJob{}
	a.mu.Unlock()
}

// While a job or a download is here, all that its project's folder may hold is off the free disk, also what it wrote there
// after the count. When it ends, that is no longer so, and it could hide what another job deleted.
func TestTheCountEndsWithAJobOrADownload(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 50
	for _, c := range []struct {
		name string
		ends func(other *agentJob)
	}{
		{"a job", a.finished},
		{"a download", func(other *agentJob) {
			a.mu.Lock()
			delete(a.jobs, other.ID)
			a.ahead.coming, a.ahead.stop = otherProject+"/x", func() {}
			a.mu.Unlock()
			a.getAhead(t.Context(), aheadItem{key: otherProject + "/x", what: "an image", sif: &SIF{SHA256: "x"}})
		}},
	} {
		h.set(func() { h.free, h.used = 300<<30, map[string]int64{} })
		writes := &agentJob{ID: job1, Project: project1, machine: a.machines[0], phase: phaseRunning, disk: 64 << 30}
		other := &agentJob{ID: job2, Project: otherProject, machine: a.machines[0], phase: phaseRunning, disk: 10 << 30}
		a.mu.Lock()
		a.jobs = map[string]*agentJob{job1: writes, job2: other}
		a.mu.Unlock()
		ownFolders(t, a, job1)
		ownFolders(t, a, job2)
		h.wrote(job1, 40)
		a.countWritten()
		h.set(func() { h.free -= 40 << 30 }) // the other project's folder grows
		h.wrote(job1, 0)
		c.ends(other)
		a.mu.Lock()
		spare, err := a.spare()
		a.jobs = map[string]*agentJob{}
		a.mu.Unlock()
		if want := int64(300 - 40 - 20 - 64 - 50); err != nil || spare>>30 != want {
			t.Errorf("%s ends: %d GB, not %d: %v", c.name, spare>>30, want, err)
		}
	}
}
