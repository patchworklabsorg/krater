package main

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// tree is how a Syncer reaches the files it syncs. Paths are absolute, under the Syncer's Dir.
//
// Inside a rented container the runner and the member's command share one container, so plain file calls are fine
// (osTree). On a provider that runs SIF files the runner is outside the sandbox and the folder it syncs is writable
// from inside it: a job could swap a file for a link to something of the host's while the runner looks, and have it
// uploaded or overwritten. jailTree opens everything relative to one folder it holds open, and can't leave it.
type tree interface {
	Stat(path string) (fs.FileInfo, error)
	// Open opens a file for reading. A jailTree refuses anything but a regular file.
	Open(path string) (*os.File, error)
	// Create makes (or empties) a file for writing.
	Create(path string) (*os.File, error)
	MkdirAll(dir string) error
	Rename(from, to string) error
	Remove(path string) error
	WalkDir(dir string, fn fs.WalkDirFunc) error
}

type osTree struct{}

func (osTree) Stat(path string) (fs.FileInfo, error)       { return os.Stat(path) }
func (osTree) Open(path string) (*os.File, error)          { return os.Open(path) }
func (osTree) Create(path string) (*os.File, error)        { return os.Create(path) }
func (osTree) MkdirAll(dir string) error                   { return os.MkdirAll(dir, 0o755) }
func (osTree) Rename(from, to string) error                { return os.Rename(from, to) }
func (osTree) Remove(path string) error                    { return os.Remove(path) }
func (osTree) WalkDir(dir string, fn fs.WalkDirFunc) error { return filepath.WalkDir(dir, fn) }

// Limits on what the runner looks at in a job's folder: a job could otherwise keep the runner walking, or make it
// hold millions of names in memory. Variables so that tests can lower them.
var (
	jailMaxEntries = 200_000
	jailMaxDepth   = 64
)

var (
	errNotRegular     = errors.New("not a regular file")
	errOutsideJail    = errors.New("outside the job's folder")
	errTooManyEntries = errors.New("too many files in the job's folder")
)

// jailTree keeps every file call inside the folder it was opened on. The folder is held open (os.Root, which uses
// openat for each step of a path), so replacing any part of a path by a link, even while a call runs, can at most lead
// to another place in the same folder. Hard links can't bring in a file from outside either: the folder is its own
// mount in the sandbox, and links don't cross mounts.
type jailTree struct {
	base string
	root *os.Root
}

// newJailTree opens `dir`. Call it before anything untrusted can write there: the folder it holds is the one `dir`
// names now.
func newJailTree(dir string) (*jailTree, error) {
	base, err := filepath.Abs(dir)
	if err != nil {
		return nil, err
	}
	info, err := os.Lstat(base)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return nil, fmt.Errorf("%s is not a folder", base)
	}
	root, err := os.OpenRoot(base)
	if err != nil {
		return nil, err
	}
	return &jailTree{base: base, root: root}, nil
}

func (t *jailTree) Close() error { return t.root.Close() }

func (t *jailTree) rel(path string) (string, error) {
	rel, err := filepath.Rel(t.base, path)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return "", errOutsideJail
	}
	return rel, nil
}

// Stat doesn't follow a link in the last step: a link is never one of the job's files.
func (t *jailTree) Stat(path string) (fs.FileInfo, error) {
	rel, err := t.rel(path)
	if err != nil {
		return nil, err
	}
	return t.root.Lstat(rel)
}

// Open doesn't wait for a FIFO's writer (O_NONBLOCK), and checks what it opened, not what the name was before.
func (t *jailTree) Open(path string) (*os.File, error) {
	rel, err := t.rel(path)
	if err != nil {
		return nil, err
	}
	f, err := t.root.OpenFile(rel, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err == nil && !info.Mode().IsRegular() {
		err = &fs.PathError{Op: "open", Path: rel, Err: errNotRegular}
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

// Create never writes through something already there: it removes the name first, then insists on making the file.
func (t *jailTree) Create(path string) (*os.File, error) {
	rel, err := t.rel(path)
	if err != nil {
		return nil, err
	}
	if err := t.root.Remove(rel); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return nil, err
	}
	return t.root.OpenFile(rel, os.O_WRONLY|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0o644)
}

func (t *jailTree) MkdirAll(dir string) error {
	rel, err := t.rel(dir)
	if err != nil || rel == "." {
		return err
	}
	return t.root.MkdirAll(rel, 0o755)
}

func (t *jailTree) Rename(from, to string) error {
	relFrom, err := t.rel(from)
	if err != nil {
		return err
	}
	relTo, err := t.rel(to)
	if err != nil {
		return err
	}
	return t.root.Rename(relFrom, relTo)
}

func (t *jailTree) Remove(path string) error {
	rel, err := t.rel(path)
	if err != nil {
		return err
	}
	return t.root.Remove(rel)
}

// WalkDir visits `dir` and what is in it, by absolute path, as filepath.WalkDir does. It never enters a link, reads
// each folder in pieces, skips folders deeper than jailMaxDepth, and gives up past jailMaxEntries entries.
func (t *jailTree) WalkDir(dir string, fn fs.WalkDirFunc) error {
	rel, err := t.rel(dir)
	if err != nil {
		return err
	}
	seen := 0
	err = t.walk(rel, 0, &seen, fn)
	if errors.Is(err, fs.SkipAll) || errors.Is(err, fs.SkipDir) {
		return nil
	}
	return err
}

func (t *jailTree) walk(rel string, depth int, seen *int, fn fs.WalkDirFunc) error {
	path := filepath.Join(t.base, rel)
	info, err := t.root.Lstat(rel)
	if err != nil {
		return fn(path, nil, err)
	}
	if !info.IsDir() {
		return nil // the folder was swapped for something else
	}
	if err := fn(path, fs.FileInfoToDirEntry(info), nil); err != nil {
		return err
	}
	// O_NOFOLLOW: a folder swapped for a link since the Lstat is refused, not entered.
	f, err := t.root.OpenFile(rel, os.O_RDONLY|syscall.O_NONBLOCK|syscall.O_NOFOLLOW|syscall.O_DIRECTORY, 0)
	if err != nil {
		return fn(path, fs.FileInfoToDirEntry(info), err)
	}
	defer f.Close()
	for {
		entries, readErr := f.ReadDir(1024)
		for _, entry := range entries {
			if *seen++; *seen > jailMaxEntries {
				return errTooManyEntries
			}
			child := filepath.Join(rel, entry.Name())
			if entry.IsDir() {
				if depth+1 > jailMaxDepth {
					continue
				}
				err = t.walk(child, depth+1, seen, fn)
				if errors.Is(err, fs.SkipDir) {
					err = nil // only that folder
				}
			} else {
				err = fn(filepath.Join(t.base, child), jailEntry{entry, t, child}, nil)
			}
			if err != nil {
				return err
			}
		}
		if errors.Is(readErr, io.EOF) {
			return nil
		}
		if readErr != nil {
			return fn(path, fs.FileInfoToDirEntry(info), readErr)
		}
	}
}

// jailEntry looks its file up through the jail: the entry a folder's listing gives would use the whole path.
type jailEntry struct {
	fs.DirEntry
	t   *jailTree
	rel string
}

func (e jailEntry) Info() (fs.FileInfo, error) { return e.t.root.Lstat(e.rel) }
