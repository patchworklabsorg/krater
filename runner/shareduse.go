package main

import (
	"os"
	"strings"
	"sync"
)

// sharedUse has how much the shared folders hold that nothing writes to now. To count a folder can take a minute, so it is
// done once, when its last job or download has ended. A count that is too high would promise disk that isn't there, so
// whatever may change the folder takes its count away first (change).
type sharedUse struct {
	mu   sync.Mutex
	used map[string]int64
	turn map[string]int // goes up with each change: a count that began before is worth nothing
}

func (u *sharedUse) change(project string) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.turn == nil {
		u.turn = map[string]int{}
	}
	u.turn[project]++
	delete(u.used, project)
}

func (u *sharedUse) get(project string) (used int64, turn int, known bool) {
	u.mu.Lock()
	defer u.mu.Unlock()
	used, known = u.used[project]
	return used, u.turn[project], known
}

func (u *sharedUse) set(project string, turn int, used int64) bool {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.turn[project] != turn {
		return false
	}
	if u.used == nil {
		u.used = map[string]int64{}
	}
	u.used[project] = used
	return true
}

// writes says if something may write to the project's shared folder: a job that is here, or a model on its way. A job that
// only gets ready counts too, so that its start takes nothing from what was reported before it. a.mu is held.
func (a *Agent) writes(project string) bool {
	for _, j := range a.jobs {
		if j.Project == project && !j.gone {
			return true
		}
	}
	return strings.HasPrefix(a.ahead.coming, project+"/")
}

// sharedLeft is what the project's shared folder may still grow by: all of it while something writes there, or when it
// wasn't counted. a.mu is held.
func (a *Agent) sharedLeft(project string) int64 {
	most := a.Config.SharedGB << 30
	used, _, known := a.sharedUse.get(project)
	if !known || a.writes(project) {
		return most
	}
	return max(most-used, 0)
}

// countShared counts the project's shared folder, if nothing writes there.
func (a *Agent) countShared(project string) {
	if a.Config.SharedGB == 0 {
		return
	}
	if _, err := os.Lstat(a.sharedPath(project)); err != nil {
		return
	}
	a.mu.Lock()
	_, turn, _ := a.sharedUse.get(project)
	busy := a.writes(project)
	a.mu.Unlock()
	if busy {
		return // counted when that ends
	}
	used, err := a.Host.Used(a.sharedPath(project))
	if err != nil {
		return
	}
	if a.sharedUse.set(project, turn, used) {
		a.wake()
	}
}

// countSharedFolders counts those that have no count yet.
func (a *Agent) countSharedFolders(projects []string) {
	for _, project := range projects {
		if _, _, known := a.sharedUse.get(project); !known {
			a.countShared(project)
		}
	}
}

// diskReport is the disk as it is, from which Krater works out what each job needs here (docs/compute/partner.md "Disk").
// Agent.spare has the same rule for the jobs that then come.
type diskReport struct {
	// Beside the machine's reserve and all that the jobs here may still need. Images that no job needs count as free, so
	// a job that uses one of them needs its room.
	FreeGB   int64 `json:"free_gb"`
	SharedGB int64 `json:"shared_gb"` // what a project's shared folder may hold
	// By project, where it is less than shared_gb: what the next job of it needs for the folder.
	SharedLeftGB map[string]int64 `json:"shared_left_gb"`
	// What the jobs here have, and another job needs no room for: it is off the free disk already.
	ProjectsHere []string `json:"projects_here"`
	ImagesInUse  []string `json:"images_in_use"`
}

// disk describes the disk of one machine, of which `spare` is free. a.mu is held.
func (a *Agent) disk(spare int64) *diskReport {
	r := &diskReport{FreeGB: max(spare, 0) / int64(len(a.machines)) >> 30, SharedGB: a.Config.SharedGB,
		SharedLeftGB: map[string]int64{}, ProjectsHere: []string{}, ImagesInUse: []string{}}
	for _, project := range a.shared.Names(maxProjects) {
		if left := roundUpGB(a.sharedLeft(project)); left < r.SharedGB {
			r.SharedLeftGB[project] = left
		}
	}
	seen := map[string]bool{}
	for _, j := range a.jobs {
		if j.gone {
			continue
		}
		if uuidPattern.MatchString(j.Project) && !seen[j.Project] {
			seen[j.Project] = true
			r.ProjectsHere = append(r.ProjectsHere, j.Project)
		}
		if sha := j.sif.SHA256; sha != "" && !seen[sha] {
			seen[sha] = true
			r.ImagesInUse = append(r.ImagesInUse, sha)
		}
	}
	return r
}

const maxProjects = 256 // in a report

func roundUpGB(bytes int64) int64 { return (bytes + 1<<30 - 1) >> 30 }
