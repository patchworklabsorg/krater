package main

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
	"time"
)

const cluster1 = "44444444-4444-4444-4444-444444444444"

func (k *pollKrater) clusterJob(id string) assignment {
	job := k.job(id, 0, 1)
	job.Cluster = cluster1
	return job
}

func TestAClustersCopiesOutliveItsJobsAndNotTheCluster(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	running(t, a, k, h, k.clusterJob(job1))
	spec := h.process(job1).spec
	folder := filepath.Join(a.State, "clusters", cluster1)
	if spec.Copies != folder || spec.Limits.CopiesBytes != 10<<30 {
		t.Fatalf("the runner was given %q and %d bytes", spec.Copies, spec.Limits.CopiesBytes)
	}
	must(t, os.WriteFile(filepath.Join(folder, "x"), []byte("a copy"), 0o600))
	a.pollAll()
	if got := k.last().Clusters; !slices.Equal(got, []string{cluster1}) {
		t.Errorf("Krater heard of %v", got)
	}
	// Krater says that it is over while its job still saves: the folder goes after that.
	k.set(func() { k.answer.Forget = []string{cluster1, "../../etc"} })
	a.pollAll()
	time.Sleep(50 * time.Millisecond)
	if _, err := os.Stat(filepath.Join(folder, "x")); err != nil {
		t.Fatal("a running job's copies are gone")
	}
	h.process(job1).exit <- 0
	until(t, "the job is gone", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return a.idle() })
	if _, err := os.Stat(filepath.Join(folder, "x")); err != nil {
		t.Fatal("the copies went with the job")
	}
	a.pollAll()
	until(t, "the copies are gone", func() bool { _, err := os.Stat(folder); return err != nil })
	a.pollAll()
	if got := k.last().Clusters; len(got) != 0 {
		t.Errorf("then Krater heard of %v", got)
	}
}

func TestCopiesOfAClusterThatNobodySpeaksOfGo(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	folder, err := a.clusters.Folder(cluster1)
	must(t, err)
	a.clean()
	if _, err := os.Stat(folder); err != nil {
		t.Fatal("they went at once")
	}
	old := time.Now().Add(-15 * 24 * time.Hour)
	must(t, os.Chtimes(filepath.Join(a.State, "clusters-used", cluster1), old, old))
	a.clean()
	if _, err := os.Stat(folder); err == nil {
		t.Error("they are still here after two weeks")
	}
}

func TestCopiesLeaveRoomForTheClustersNextJobHere(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	keep := (a.Config.ReserveDiskGB + 2*a.Config.SharedGB) << 30 // for both GPUs' projects
	for _, c := range []struct {
		free, used, want int64 // GB beside what the machine and its projects keep
	}{
		{10 + 60 + 50, 0, 10}, // as much as the job's disk
		{10 + 60 + 4, 0, 4},   // what is left
		{10 + 60 + 4, 3, 7},   // and what they have already
		{10 + 60, 0, 0},       // nothing: then there are none
	} {
		h.set(func() {
			h.free = keep + c.free<<30 + a.Config.SharedGB<<30
			h.used = map[string]int64{cluster1: c.used << 30}
		})
		j := &agentJob{ID: job1, Project: project1, Cluster: cluster1, disk: 10 << 30, phase: phaseRunning, machine: a.machines[0]}
		a.mu.Lock()
		a.jobs[job1] = j
		a.mu.Unlock()
		folder, most := a.copiesFolder(j)
		if most != c.want<<30 || (folder == "") != (c.want == 0) {
			t.Errorf("%+v: %q, %d GB", c, folder, most>>30)
		}
		a.mu.Lock()
		delete(a.jobs, job1)
		a.mu.Unlock()
	}
	// A job that isn't a cluster's has none, and one from a Krater that names something else doesn't start.
	if folder, _ := a.copiesFolder(&agentJob{ID: job2, disk: 10 << 30}); folder != "" {
		t.Error("a job on its own has a folder for copies")
	}
	job := k.job(job2, 0)
	job.Cluster = "../x"
	k.set(func() { k.answer.Jobs = []assignment{job} })
	a.pollAll()
	a.pollAll()
	if got := phaseOf(k.last(), job2); got != "interrupted: the cluster has no proper id" {
		t.Errorf("Krater heard %q", got)
	}
}
