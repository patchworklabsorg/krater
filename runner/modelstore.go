package main

import (
	"os"
	"path/filepath"
	"slices"
	"time"
)

// The machine keeps each public model once, whatever projects use it (docs/compute/models.md "Stored once"):
//
//	<state>/models/.krater/files/<id>   as in a project's shared folder (keep_linux.go), but in no sandbox
//	<state>/jobs/<id>/models/<id>       a job's own names for the files that it uses, read-only in its sandbox
//
// The job's runner and the agent fill it. Krater says which files another machine of the site has too, and the agent
// removes those once no job here uses them.

// modelStore is the agent's view of it.
type modelStore interface {
	closingKeeper
	// Idle are the files that no job uses, with their size: whole ones by id, and what is left of others as `<id>.part`.
	Idle() (map[string]int64, error)
	// Forget removes those of them that `which` chooses.
	Forget(which func(id string, unused time.Duration) bool) (int, error)
	// Lend gives a job its names for those of the files that are here, and returns their size. They stay as long as the
	// job has them.
	Lend(ids []string, view string) int64
}

// modelsShare: all models together may take this many times what one project's shared folder may.
const modelsShare = 4

func (a *Agent) modelsBytes() int64 { return modelsShare * a.Config.SharedGB << 30 }

// openModels opens the store, or removes the one that is left from when the machine kept files.
func (a *Agent) openModels() error {
	folder := filepath.Join(a.State, "models")
	if a.Config.SharedGB == 0 {
		removeFolder(folder)
		return nil
	}
	if err := os.MkdirAll(folder, 0o700); err != nil {
		return err
	}
	spare := func() int64 {
		free, err := a.Host.Free(folder)
		if err != nil {
			return 0
		}
		return free - a.keepFree()
	}
	store, err := openStore(folder, "", a.modelsBytes(), spare)
	if err != nil {
		logf("this machine keeps no models for all projects: %v", err)
		return nil
	}
	a.models, a.modelsAt = store, folder
	return nil
}

// kept are the folders with files that the site's other machines may ask for.
func (a *Agent) kept() []string {
	folders := projectFolders(a.shared.root)
	if a.models != nil {
		folders = append(folders, a.modelsAt)
	}
	return folders
}

func (a *Agent) idleModels() []string {
	if a.models == nil {
		return nil
	}
	idle, err := a.models.Idle()
	if err != nil {
		return nil // the next poll says it
	}
	ids := []string{}
	for id := range idle {
		if sha256Hex.MatchString(id) {
			ids = append(ids, id)
		}
	}
	slices.Sort(ids)
	return ids[:min(len(ids), 1000)]
}

// idleBytes is the room that the store can make for jobs.
func (a *Agent) idleBytes() (total int64) {
	if a.models == nil {
		return 0
	}
	idle, _ := a.models.Idle()
	for _, bytes := range idle {
		total += bytes
	}
	return total
}

// forgetModels removes files that another machine of the site has.
func (a *Agent) forgetModels(ids []string) {
	if a.models == nil || len(ids) == 0 {
		return
	}
	count, err := a.models.Forget(func(id string, _ time.Duration) bool { return slices.Contains(ids, id) })
	if err != nil || count == 0 {
		return
	}
	logf("removed %d files of models that another machine has too", count)
	a.mu.Lock()
	defer a.mu.Unlock()
	a.ahead.models = nil // a model that a job needs here again comes again
}

// lendModels keeps what is here of a new job's model from making way for the job itself.
func (a *Agent) lendModels(j *agentJob, folder string, ids []string) {
	if a.models == nil || len(ids) == 0 {
		return
	}
	view := filepath.Join(folder, "models")
	if err := os.MkdirAll(view, 0o700); err != nil {
		return
	}
	lent := a.models.Lend(ids, view)
	a.mu.Lock()
	defer a.mu.Unlock()
	j.lent = min(lent, j.disk)
}

// relieveModels makes room for a job: `enough` says when to stop. Those that weren't used for longest go first.
func (a *Agent) relieveModels(enough func() bool) {
	if a.models == nil {
		return
	}
	if count, _ := a.models.Forget(func(string, time.Duration) bool { return !enough() }); count > 0 {
		logf("removed %d files of models: a job needs the room", count)
	}
}

// oldModels go like the shared folders of projects that aren't used.
func (a *Agent) oldModels() {
	if a.models == nil {
		return
	}
	keep := time.Duration(a.Config.SharedKeepDays) * 24 * time.Hour
	if count, _ := a.models.Forget(func(_ string, unused time.Duration) bool { return unused > keep }); count > 0 {
		logf("removed %d files of models that no job used for %d days", count, a.Config.SharedKeepDays)
	}
}
