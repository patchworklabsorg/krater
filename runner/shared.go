package main

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"time"
)

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

// sharedFolders gives each project a folder on this machine that outlives its jobs (docs/compute/partner.md "Shared
// files"). There is a second set, of each cluster's folder for copies of checkpoints, which no sandbox ever has: there a
// `project` is a cluster. All jobs run as one user, so file permissions don't keep projects apart: only its own folder is in a job's
// sandbox.
type sharedFolders struct {
	root string
	used string // one empty file for each project, whose time is the last use; out of the jobs' reach
	keep time.Duration
	what string     // for the journal
	mu   sync.Mutex // a job that starts, or a removal
	// When set, it is told of each folder that goes.
	changed func(project string)
}

func newSharedFolders(state string, keepDays int) (*sharedFolders, error) {
	return keptFolders(state, "shared", "the shared folder of project", keepDays)
}

func keptFolders(state, name, what string, keepDays int) (*sharedFolders, error) {
	s := &sharedFolders{root: filepath.Join(state, name), used: filepath.Join(state, name+"-used"), what: what,
		keep: time.Duration(keepDays) * 24 * time.Hour}
	return s, errors.Join(os.MkdirAll(s.root, 0o700), os.MkdirAll(s.used, 0o700))
}

// projectFolder makes <root>/<project> if it isn't there, and refuses anything but a folder: a link would take the
// job's sandbox elsewhere. Jobs can't put one there, because only the project's folder itself is ever in a sandbox.
func projectFolder(root, project string) (string, error) {
	if !uuidPattern.MatchString(project) {
		return "", errors.New("the project has no proper id")
	}
	path := filepath.Join(root, project)
	if err := os.Mkdir(path, 0o700); err != nil && !errors.Is(err, os.ErrExist) {
		return "", err
	}
	info, err := os.Lstat(path)
	if err != nil {
		return "", err
	}
	if !info.IsDir() {
		return "", errors.New("a project's shared folder isn't a folder")
	}
	return path, nil
}

// Folder is the project's folder, made if it isn't there.
func (s *sharedFolders) Folder(project string) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	path, err := projectFolder(s.root, project)
	if err != nil {
		return "", err
	}
	return path, s.touch(project)
}

func (s *sharedFolders) touch(project string) error {
	return writeFile(filepath.Join(s.used, project), nil)
}

// Clean removes the folders of projects that no job used for long, except `live` ones.
func (s *sharedFolders) Clean(live func() map[string]bool) {
	entries, err := os.ReadDir(s.root)
	if err != nil {
		logf("the shared folder can't be read: %v", err)
		return
	}
	for _, e := range entries {
		if e.IsDir() && uuidPattern.MatchString(e.Name()) { // anything else isn't this agent's
			s.cleanProject(e.Name(), live)
		}
	}
	left, _ := filepath.Glob(filepath.Join(s.root, ".removing-*"))
	for _, path := range left {
		removeFolder(path)
	}
}

func (s *sharedFolders) cleanProject(project string, live func() map[string]bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if live()[project] {
		_ = s.touch(project) // the time runs from the end of the last job
		return
	}
	info, err := os.Stat(filepath.Join(s.used, project))
	if err != nil { // first seen now
		_ = s.touch(project)
		return
	}
	if time.Since(info.ModTime()) < s.keep {
		return
	}
	s.setAside(project, fmt.Sprintf("no job used it for %d days", int(s.keep.Hours()/24)))
}

// setAside puts it out of the way first, so that a job that starts now gets a new folder and not half of the old one.
func (s *sharedFolders) setAside(project, why string) bool {
	away := fmt.Sprintf(".removing-%s-%d", project, time.Now().UnixNano())
	if err := os.Rename(filepath.Join(s.root, project), filepath.Join(s.root, away)); err != nil {
		logf("removing %s %s: %v", s.what, project, err)
		return false
	}
	if s.changed != nil {
		s.changed(project)
	}
	logf("removing %s %s: %s", s.what, project, why)
	_ = os.Remove(filepath.Join(s.used, project))
	return true
}

// Empty removes a project's folder. It does nothing, and says so, while one of the `live` projects is this one.
func (s *sharedFolders) Empty(project, why string, live func() map[string]bool) bool {
	s.mu.Lock()
	gone := !live()[project] && s.setAside(project, why)
	s.mu.Unlock()
	return gone
}

// Names are the projects that have a folder, at most `most` of them.
func (s *sharedFolders) Names(most int) []string {
	entries, _ := os.ReadDir(s.root)
	names := []string{}
	for _, e := range entries {
		if e.IsDir() && uuidPattern.MatchString(e.Name()) && len(names) < most {
			names = append(names, e.Name())
		}
	}
	return names
}

// capped keeps the first `max` bytes written to it.
type capped struct {
	bytes.Buffer
	max int
}

func (c *capped) Write(p []byte) (int, error) {
	if room := c.max - c.Len(); room > 0 {
		c.Buffer.Write(p[:min(room, len(p))])
	}
	return len(p), nil
}

// removeFolder removes a folder of a job's that has ended, whatever modes the job gave its folders. It follows no
// link (os.Root).
func removeFolder(path string) {
	root, err := os.OpenRoot(filepath.Dir(path))
	if err != nil {
		return
	}
	defer root.Close()
	name := filepath.Base(path)
	if err := root.RemoveAll(name); err == nil {
		return
	}
	openUp(root, name, 0)
	if err := root.RemoveAll(name); err != nil {
		logf("a folder can't be removed: %v", err)
	}
}

// openUp gives this user its rights on every folder below, which RemoveAll needs.
func openUp(root *os.Root, dir string, depth int) {
	info, err := root.Lstat(dir)
	if err != nil || !info.IsDir() || depth > 10_000 {
		return
	}
	_ = root.Chmod(dir, 0o700)
	f, err := root.Open(dir)
	if err != nil {
		return
	}
	entries, _ := f.ReadDir(-1)
	f.Close()
	for _, e := range entries {
		if e.IsDir() {
			openUp(root, filepath.Join(dir, e.Name()), depth+1)
		}
	}
}

// writeFile replaces a file as a whole: a reader sees the old or the new one, also after a power cut.
func writeFile(path string, data []byte) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".new-")
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	if err = errors.Join(err, f.Sync(), f.Close()); err == nil {
		err = os.Rename(f.Name(), path)
	}
	if err != nil {
		_ = os.Remove(f.Name())
	}
	return err
}
