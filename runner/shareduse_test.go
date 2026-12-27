package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

const otherProject = "99999999-9999-9999-9999-999999999999"

// fits is Krater's rule (`Room` in krater/partner/room.py) for the last of jobs that come with one answer.
func (r *diskReport) fits(jobs ...assignment) bool {
	need := int64(0)
	projects, images := map[string]bool{}, map[string]bool{}
	for _, project := range r.ProjectsHere {
		projects[project] = true
	}
	for _, sha := range r.ImagesInUse {
		images[sha] = true
	}
	for i, j := range jobs {
		need += j.DiskGB
		if !images[j.SIF.SHA256] {
			images[j.SIF.SHA256] = true
			need += roundUpGB(j.SIF.Bytes)
		}
		if !projects[j.Project] {
			projects[j.Project] = true
			left, known := r.SharedLeftGB[j.Project]
			if !known || i < len(jobs)-1 { // the ones before it are here when it comes
				left = r.SharedGB
			}
			need += left
		}
	}
	return need <= r.FreeGB
}

// keeps gives the project a shared folder that holds this much.
func keeps(t *testing.T, a *Agent, h *fakeHost, project string, gb int64) {
	t.Helper()
	if _, err := a.shared.Folder(project); err != nil {
		t.Fatal(err)
	}
	h.set(func() { h.used[project] = gb << 30 })
	a.sharedUse.change(project)
	a.countShared(project)
}

func reported(a *Agent) *diskReport {
	r, _ := a.request(a.machines[0])
	return r.Disk
}

// Agent.accept takes a job when spare says that nothing is missing, for each job of an answer after the ones before it.
func TestTheAgentAcceptsWhatFitsByItsReport(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 50
	accepted, refused := 0, 0
	for _, c := range []struct {
		name                               string
		sameProject, sameImage, cached     bool
		kept, diskA, diskB, imageA, imageB int64
	}{
		{"nothing is here", false, false, false, 0, 40, 25, 7, 12},
		{"its files are here", false, false, false, 41, 40, 25, 7, 12},
		{"its image is here", false, false, true, 41, 40, 25, 7, 12},
		{"one project", true, true, false, 30, 40, 25, 7, 7},
		{"one project, its image is here", true, true, true, 60, 40, 25, 7, 7},
	} {
		first, second := k.job(job1, 0), k.job(job2, 1)
		first.DiskGB, second.DiskGB = c.diskA, c.diskB
		first.SIF.Bytes, second.SIF.Bytes = c.imageA<<30, c.imageB<<30
		if !c.sameImage {
			second.SIF.SHA256 = sha("another image")
		}
		if !c.sameProject {
			second.Project = otherProject
		}
		keeps(t, a, h, first.Project, c.kept)
		image := filepath.Join(a.images.Dir, first.SIF.SHA256+".sif")
		_ = os.Remove(image)
		if c.cached {
			if err := errors.Join(os.WriteFile(image, nil, 0o600), os.Truncate(image, c.imageA<<30)); err != nil {
				t.Fatal(err)
			}
		}
		for n := int64(0); n < 560; n++ { // half of the time, the first runs before the second comes
			free, phase := 20+n/2, []string{phaseStarting, phaseRunning}[n%2]
			h.set(func() { h.free = free << 30 })
			report, jobs := reported(a), []assignment{first, second}
			for i, each := range jobs {
				j := &agentJob{ID: each.ID, Project: each.Project, machine: a.machines[0], phase: phaseStarting, disk: each.DiskGB << 30, sif: *each.SIF}
				a.mu.Lock()
				spare, err := a.spare(j)
				a.jobs[j.ID] = j
				a.mu.Unlock()
				if i == 0 && phase == phaseRunning { // its image is on the disk now
					a.mu.Lock()
					j.phase = phase
					a.mu.Unlock()
					a.images.hold(j.sif.SHA256, 1)
					if !c.cached {
						_ = errors.Join(os.WriteFile(image, nil, 0o600), os.Truncate(image, c.imageA<<30))
						h.set(func() { h.free -= c.imageA << 30 })
					}
				}
				got := err == nil && spare >= 0
				if want := report.fits(jobs[:i+1]...); got != want {
					t.Errorf("%s, %d GB free: job %d accepted %v, by the report %v", c.name, free, i+1, got, want)
				}
				if !got {
					refused++
					break
				}
				accepted++
			}
			a.mu.Lock()
			clear(a.jobs)
			a.mu.Unlock()
			if phase == phaseRunning {
				a.images.hold(first.SIF.SHA256, -1)
				if !c.cached {
					_ = os.Remove(image)
				}
			}
		}
	}
	if accepted < 500 || refused < 500 {
		t.Errorf("%d accepted and %d refused: the test shows little", accepted, refused)
	}
}

func TestADiskReportCountsWhatIsThereOnce(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 239 << 30, used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 50
	job := k.job(job1, 0)
	keeps(t, a, h, job.Project, 32)
	r := reported(a)
	if left, known := r.SharedLeftGB[job.Project]; r.FreeGB != 219 || r.SharedGB != 50 || left != 18 || !known || len(r.ImagesInUse) != 0 {
		t.Errorf("%+v", r)
	}
	running(t, a, k, h, job)
	r = reported(a)
	// While it runs, its folder counts in full: it may delete files and write them again.
	if want := 219 - job.DiskGB - 50; r.FreeGB != want || !slices.Equal(r.ProjectsHere, []string{job.Project}) || len(r.ImagesInUse) != 1 {
		t.Errorf("%d GB, not %d: %+v", r.FreeGB, want, r)
	}
}

func TestNoFiguresWhileNoJobMayCome(t *testing.T) {
	k := newPollKrater(t)
	a := newAgent(t, k, &fakeHost{})
	a.heldUntil = time.Now().Add(time.Minute)
	if r, _ := a.request(a.machines[0]); r.Disk != nil || r.DiskFreeGB != 0 {
		t.Errorf("%+v", r)
	}
}

// Two kinds of GPU are two machines for Krater, with one disk.
func TestTwoMachinesOnOneHostShareTheFigures(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{free: 220 << 30, gpus: []GPU{gpu(1, "A"), gpu(2, "B")}}
	a := newAgent(t, k, h)
	if r := reported(a); r.FreeGB != 100 {
		t.Errorf("%d GB", r.FreeGB)
	}
}

func TestACountOfASharedFolderEndsWithWhatChangesIt(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 50
	job := k.job(job1, 0)
	left := func() int64 {
		a.mu.Lock()
		defer a.mu.Unlock()
		return a.sharedLeft(job.Project) >> 30
	}
	if left() != 50 {
		t.Error("a folder that isn't there has a count")
	}
	keeps(t, a, h, job.Project, 30)
	if left() != 20 {
		t.Errorf("%d GB left", left())
	}

	running(t, a, k, h, job)
	if left() != 50 {
		t.Errorf("%d GB left while a job runs", left())
	}
	a.countShared(job.Project) // nothing is counted now
	if left() != 50 {
		t.Error("counted while a job writes")
	}
	h.set(func() { h.used[job.Project] = 45 << 30 }) // it fills up
	h.process(job1).exit <- 0
	until(t, "it is counted again", func() bool { return left() == 5 })

	// A model on its way writes there too.
	a.mu.Lock()
	a.ahead.coming = job.Project + "/" + job2
	a.mu.Unlock()
	if left() != 50 {
		t.Error("counted while a model comes")
	}
	a.mu.Lock()
	a.ahead.coming = ""
	a.mu.Unlock()

	if !a.shared.Empty(job.Project, "the test wants it", func() map[string]bool { return nil }) {
		t.Fatal("not emptied")
	}
	if left() != 50 {
		t.Error("a folder that was emptied still has its count")
	}

	// A job that began while the folder was counted.
	_, turn, _ := a.sharedUse.get(job.Project)
	a.sharedUse.change(job.Project)
	if a.sharedUse.set(job.Project, turn, 40<<30) || left() != 50 {
		t.Error("an old count counts")
	}
}

func TestSharedFoldersAreCountedWhenTheAgentStarts(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{used: map[string]int64{}}
	a := newAgent(t, k, h)
	project := k.job(job1, 0).Project
	if _, err := a.shared.Folder(project); err != nil {
		t.Fatal(err)
	}
	h.set(func() { h.used[project] = 30<<30 + 1 })
	config := *a.Config
	config.SharedGB = 50
	b := againAgent(t, k, h, &config, a.State)
	until(t, "it is counted", func() bool { return fmt.Sprint(reported(b).SharedLeftGB) == fmt.Sprint(map[string]int64{project: 20}) })
}
