package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const (
	projectA = "9c1d0000-0000-4000-8000-00000000000a"
	projectB = "9c1d0000-0000-4000-8000-00000000000b"
)

func TestSharedFoldersOnTheMachine(t *testing.T) {
	state := t.TempDir()
	root := filepath.Join(state, "shared")
	s, err := newSharedFolders(state, 14)
	if err != nil {
		t.Fatal(err)
	}
	path, err := s.Folder(projectA)
	if err != nil || path != filepath.Join(root, projectA) {
		t.Fatal(path, err)
	}
	if info, _ := os.Stat(path); info.Mode().Perm() != 0o700 {
		t.Errorf("mode %v", info.Mode())
	}
	if err := os.Symlink("/etc", filepath.Join(root, projectB)); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{projectB, "../x", "", strings.ToUpper(projectA)} {
		if path, err := s.Folder(bad); err == nil {
			t.Errorf("project %q got %s", bad, path)
		}
	}
}

func TestOnlyFoldersThatNoJobUsesAreRemoved(t *testing.T) {
	state, outside := t.TempDir(), t.TempDir()
	root := filepath.Join(state, "shared")
	s, err := newSharedFolders(state, 14)
	if err != nil {
		t.Fatal(err)
	}
	live := map[string]bool{projectA: true}
	defer removeFolder(filepath.Join(root, projectA)) // testing itself can't
	liveNow := func() map[string]bool { return live }
	keep := filepath.Join(outside, "keep")
	_ = os.WriteFile(keep, nil, 0o600)
	for _, project := range []string{projectA, projectB} {
		path, err := s.Folder(project)
		if err != nil {
			t.Fatal(err)
		}
		// A job can leave folders that nobody can open, and links.
		_ = os.MkdirAll(filepath.Join(path, "a", "b"), 0o700)
		_ = os.WriteFile(filepath.Join(path, "a", "b", "model"), nil, 0o400)
		_ = os.Symlink(outside, filepath.Join(path, "link"))
		_ = os.Chmod(filepath.Join(path, "a", "b"), 0)
		_ = os.Chmod(filepath.Join(path, "a"), 0)
	}
	_ = os.Mkdir(filepath.Join(root, "someone-elses"), 0o700)
	age := func(project string, days int) {
		at := time.Now().Add(-time.Duration(days) * 24 * time.Hour)
		if err := os.Chtimes(filepath.Join(state, "shared-used", project), at, at); err != nil {
			t.Fatal(err)
		}
	}
	has := func(project string) bool { _, err := os.Lstat(filepath.Join(root, project)); return err == nil }
	age(projectA, 100)
	age(projectB, 13)
	s.Clean(liveNow)
	if !has(projectA) || !has(projectB) {
		t.Fatal("a folder went too soon")
	}
	live = nil
	age(projectB, 15)
	_ = os.WriteFile(filepath.Join(state, "shared-used", "someone-elses"), nil, 0o600)
	age("someone-elses", 100)
	s.Clean(liveNow)
	if !has(projectA) {
		t.Error("the days didn't start again at the end of the last job")
	}
	if left, _ := filepath.Glob(filepath.Join(root, ".removing-*")); has(projectB) || len(left) > 0 {
		t.Error("an unused folder stays")
	}
	if !has("someone-elses") {
		t.Error("a folder that isn't a project's went")
	}
	if _, err := os.Stat(keep); err != nil {
		t.Error("the removal followed a link")
	}
	// Without a record of its use, a folder's days start now.
	_ = os.Remove(filepath.Join(state, "shared-used", projectA))
	s.Clean(liveNow)
	if !has(projectA) {
		t.Error("a folder without a record went at once")
	}
	// One that is full goes at once, but never under a job.
	live = map[string]bool{projectA: true}
	if s.Empty(projectA, "it is full", liveNow) || !has(projectA) {
		t.Error("the folder went while a job used it")
	}
	live = nil
	_ = os.Chmod(filepath.Join(root, projectA), 0)
	if !s.Empty(projectA, "it is full", liveNow) {
		t.Error("it says that the folder stays")
	}
	s.Clean(liveNow)
	if left, _ := filepath.Glob(filepath.Join(root, ".removing-*")); has(projectA) || len(left) > 0 {
		t.Error("the full folder stays")
	}
}
