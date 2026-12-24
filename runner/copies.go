package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// copyStore is a cluster's folder on this machine (docs/compute/clusters.md "Copies on another machine"): copies of other
// machines' checkpoints, and this machine's own from when it had to stop. It is outside the job's folder and no sandbox has
// it, so it is there for as long as the cluster is.
//
//	<number>/step-<n>/         the files that the machine with this number saved
//	<number>/step-<n>.r<round> their list, when all of them are here. It names the round in which they were taken
//	<number>/step-<n>.new      the list of a copy that isn't complete
type copyStore struct {
	files *jailTree
	most  int64        // bytes, for all of it
	spare func() int64 // what the disk has left for it

	mu     sync.Mutex
	keep   []int64               // the steps that Krater wants kept
	coming map[int]*comingCopies // by number
}

type copiedFile struct {
	Name string `json:"name"` // below the step's folder
	Size int64  `json:"size"`
	Time int64  `json:"time"` // when its owner last wrote it
}

type comingCopies struct {
	step  int64
	round int
	files map[string]copiedFile
}

var errNoCopyRoom = errors.New("there is no room for the copy")

func newCopyStore(dir string, most int64, spare func() int64) (*copyStore, error) {
	files, err := newJailTree(dir)
	if err != nil {
		return nil, err
	}
	return &copyStore{files: files, most: most, spare: spare, coming: map[int]*comingCopies{}}, nil
}

func (c *copyStore) path(parts ...string) string {
	return filepath.Join(append([]string{c.files.base}, parts...)...)
}

func stepName(step int64) string { return fmt.Sprintf("step-%d", step) }

// each calls fn for every list, of whole copies (round > 0) and of those that aren't (0). c.mu is held.
func (c *copyStore) each(fn func(number int, step int64, round int)) {
	numbers, _ := os.ReadDir(c.files.base)
	for _, dir := range numbers {
		number, err := strconv.Atoi(dir.Name())
		if err != nil || !dir.IsDir() || number < 1 || number > clusterMost {
			continue
		}
		entries, _ := os.ReadDir(c.path(dir.Name()))
		for _, e := range entries {
			name, kind, ok := strings.Cut(e.Name(), ".")
			step, _, isStep := stepOf(name + "/")
			if !ok || !isStep || e.IsDir() {
				continue
			}
			round := 0
			if kind != "new" {
				if round, err = strconv.Atoi(strings.TrimPrefix(kind, "r")); err != nil || round < 1 {
					continue
				}
			}
			fn(number, step, round)
		}
	}
}

// held are the whole copies: for each number, its steps with their rounds.
func (c *copyStore) held() map[int]map[int64]int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.whole()
}

func (c *copyStore) whole() map[int]map[int64]int {
	found := map[int]map[int64]int{}
	c.each(func(number int, step int64, round int) {
		if round == 0 {
			return
		}
		if found[number] == nil {
			found[number] = map[int64]int{}
		}
		found[number][step] = max(found[number][step], round)
	})
	return found
}

func (c *copyStore) listPath(number int, step int64, round int) string {
	kind := "new"
	if round > 0 {
		kind = fmt.Sprintf("r%d", round)
	}
	return c.path(strconv.Itoa(number), stepName(step)+"."+kind)
}

func (c *copyStore) filePath(number int, step int64, name string) string {
	return c.path(strconv.Itoa(number), stepName(step), filepath.FromSlash(name))
}

func (c *copyStore) readList(number int, step int64, round int) ([]copiedFile, error) {
	f, err := c.files.Open(c.listPath(number, step, round))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var list []copiedFile
	return list, json.NewDecoder(f).Decode(&list)
}

func (c *copyStore) writeList(number int, step int64, round int, list []copiedFile) error {
	data, err := json.Marshal(list)
	if err != nil {
		return err
	}
	return writeFile(c.listPath(number, step, round), data)
}

// drop removes a step's copy. Its lists go first: files without one count as nothing.
func (c *copyStore) drop(number int, step int64) error {
	if coming := c.coming[number]; coming != nil && coming.step == step {
		delete(c.coming, number)
	}
	var lists []string
	c.each(func(n int, s int64, round int) {
		if n == number && s == step {
			lists = append(lists, c.listPath(n, s, round))
		}
	})
	for _, path := range lists {
		if err := c.files.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
			return err
		}
	}
	return removeIn(c.files.root, filepath.Join(strconv.Itoa(number), stepName(step)))
}

// removeIn removes a folder, whatever modes a job gave to what is in it.
func removeIn(root *os.Root, name string) error {
	if root.RemoveAll(name) == nil {
		return nil
	}
	openUp(root, name, 0)
	return root.RemoveAll(name)
}

func (c *copyStore) dropWhere(goes func(number int, step int64) bool) {
	type copied struct {
		number int
		step   int64
	}
	found := map[copied]bool{}
	c.each(func(number int, step int64, _ int) {
		if goes(number, step) {
			found[copied{number, step}] = true
		}
	})
	for each := range found {
		if err := c.drop(each.number, each.step); err != nil {
			journalf("a copy of a checkpoint can't be removed: %v", oneLine(err))
		}
	}
}

// Keep removes what is older than the steps that Krater wants kept: two that every machine has, and has copied.
func (c *copyStore) Keep(steps []int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.keep = steps
	if len(steps) >= 2 {
		c.dropWhere(func(_ int, step int64) bool { return step < slices.Min(steps) })
	}
}

// Rewind removes the steps after the one that the machines go on from: they are of a run that was given up.
func (c *copyStore) Rewind(from *int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.dropWhere(func(_ int, step int64) bool { return from == nil || step > *from })
	// Until Krater names the steps to keep in the new round, this is the one that all of them need.
	if c.keep = nil; from != nil {
		c.keep = []int64{*from}
	}
}

func (c *copyStore) used() (total int64) {
	_ = c.files.WalkDir(c.files.base, func(_ string, d fs.DirEntry, err error) error {
		if err == nil && d.Type().IsRegular() {
			if info, err := d.Info(); err == nil {
				total += info.Size()
			}
		}
		return nil
	})
	return total
}

// Begin says which files of the copy are here already, or that all of them are.
func (c *copyStore) Begin(number int, step int64, round int, list []copiedFile) (have []string, done bool, err error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	want, size := map[string]copiedFile{}, int64(0)
	for _, f := range list {
		clean := filepath.ToSlash(filepath.Clean(filepath.FromSlash(f.Name)))
		if clean != f.Name || !filepath.IsLocal(filepath.FromSlash(f.Name)) || f.Name == "." || isPartial(f.Name) ||
			len(f.Name) > jailMaxPath || f.Size < 0 || size+f.Size < size {
			return nil, false, errors.New("the copy has a file with a wrong name or size")
		}
		want[f.Name] = f
		size += f.Size
	}
	if _, ok := want[stepDone]; !ok || len(want) != len(list) || len(list) > jailMaxEntries || round < 1 {
		return nil, false, errors.New("the copy isn't of a finished step")
	}
	same := func(at int) bool {
		old, err := c.readList(number, step, at)
		return err == nil && len(old) == len(want) && !slices.ContainsFunc(old, func(f copiedFile) bool { return want[f.Name] != f })
	}
	if at := c.whole()[number][step]; at > 0 {
		if same(at) {
			if at != round {
				err = c.files.Rename(c.listPath(number, step, at), c.listPath(number, step, round))
			}
			return nil, true, err
		}
		if err := c.drop(number, step); err != nil {
			return nil, false, err
		}
	}
	if err := c.files.MkdirAll(c.path(strconv.Itoa(number))); err != nil {
		return nil, false, err
	}
	missing := size
	if same(0) {
		for name, f := range want {
			if info, err := c.files.Stat(c.filePath(number, step, name)); err == nil && info.Size() == f.Size {
				have = append(have, name)
				missing -= f.Size
			}
		}
	} else if err := c.drop(number, step); err != nil {
		return nil, false, err
	}
	fits := func() bool { return c.used()+missing <= c.most && missing <= c.spare() }
	if !fits() {
		c.dropWhere(func(_ int, s int64) bool { return s != step && !slices.Contains(c.keep, s) })
		if !fits() {
			return nil, false, errNoCopyRoom
		}
	}
	c.coming[number] = &comingCopies{step: step, round: round, files: want}
	return have, false, c.writeList(number, step, 0, list)
}

// Put stores one file of a copy that has begun.
func (c *copyStore) Put(number int, step int64, name string, from io.Reader) error {
	c.mu.Lock()
	coming := c.coming[number]
	c.mu.Unlock()
	if coming == nil || coming.step != step {
		return errors.New("no copy of this step has begun")
	}
	want, ok := coming.files[name]
	if !ok {
		return errors.New("the copy has no such file")
	}
	path := c.filePath(number, step, name)
	if err := c.files.MkdirAll(filepath.Dir(path)); err != nil {
		return err
	}
	tmp := path + ".krater-partial"
	f, err := c.files.Create(tmp)
	if err != nil {
		return err
	}
	n, err := io.Copy(f, io.LimitReader(from, want.Size+1))
	if err == nil && n != want.Size {
		err = io.ErrUnexpectedEOF
	}
	// On the disk before the list says that it is there: this copy is for when power fails too.
	if err = errors.Join(err, f.Sync(), f.Close()); err == nil {
		err = errors.Join(c.files.Chtimes(tmp, time.Unix(0, want.Time)), c.files.Rename(tmp, path))
	}
	if err != nil {
		_ = c.files.Remove(tmp)
	}
	return err
}

// Finish makes the copy count, when all its files are here.
func (c *copyStore) Finish(number int, step int64) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	coming := c.coming[number]
	if coming == nil || coming.step != step {
		return errors.New("no copy of this step has begun")
	}
	for name, want := range coming.files {
		if info, err := c.files.Stat(c.filePath(number, step, name)); err != nil || info.Size() != want.Size {
			return errors.New("a file of the copy is missing")
		}
	}
	delete(c.coming, number)
	return c.files.Rename(c.listPath(number, step, 0), c.listPath(number, step, coming.round))
}

// List are the files of a whole copy.
func (c *copyStore) List(number int, step int64) ([]copiedFile, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	round := c.whole()[number][step]
	if round == 0 {
		return nil, fs.ErrNotExist
	}
	return c.readList(number, step, round)
}

// Open is one file of a whole copy.
func (c *copyStore) Open(number int, step int64, name string) (*os.File, error) {
	if !filepath.IsLocal(filepath.FromSlash(name)) {
		return nil, fs.ErrNotExist
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.whole()[number][step] == 0 {
		return nil, fs.ErrNotExist
	}
	return c.files.Open(c.filePath(number, step, name))
}

// stepFiles are the files of a step's folder that count, with its DONE last. Without a DONE it isn't finished.
func stepFiles(files tree, dir string) ([]copiedFile, error) {
	var list []copiedFile
	done := -1
	err := files.WalkDir(dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(dir, path)
		name := filepath.ToSlash(rel)
		if isPartial(name) {
			return nil
		}
		if name == stepDone {
			done = len(list)
		}
		list = append(list, copiedFile{name, info.Size(), info.ModTime().UnixNano()})
		return nil
	})
	if err == nil && done < 0 {
		err = errors.New("the step has no DONE")
	}
	if err != nil {
		return nil, err
	}
	last := list[done]
	return append(slices.Delete(list, done, done+1), last), nil
}

// ownSteps is how many of its own steps a machine keeps when it stops.
const ownSteps = 3

// KeepOwn takes this machine's newest finished steps out of the job's folder, which goes when the job ends. They stay on
// the same disk, so that takes no time. Nothing of the job's may run any more.
func (c *copyStore) KeepOwn(number, round int, job *jailTree, checkpoints string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	inside, err := job.rel(checkpoints)
	if err != nil || round < 1 {
		return
	}
	steps := finishedSteps(job, checkpoints)
	slices.Reverse(steps)
	kept := []string{}
	for _, step := range steps[:min(len(steps), ownSteps)] {
		list, err := stepFiles(job, filepath.Join(checkpoints, stepName(step)))
		size := int64(0)
		for _, f := range list {
			size += f.Size
		}
		if err == nil && c.used()+size > c.most {
			c.dropWhere(func(_ int, s int64) bool { return !slices.Contains(c.keep, s) && !slices.Contains(steps, s) })
			if c.used()+size > c.most {
				err = errNoCopyRoom
			}
		}
		if err == nil {
			err = c.drop(number, step)
		}
		if err == nil {
			err = c.files.MkdirAll(c.path(strconv.Itoa(number)))
		}
		if err == nil {
			err = moveFolder(job.root, inside, c.files.root, strconv.Itoa(number), stepName(step))
		}
		if err == nil {
			err = c.writeList(number, step, round, list)
		}
		if err != nil {
			logf("step %d isn't kept on this machine: %v", step, oneLine(err))
			continue
		}
		kept = append(kept, strconv.FormatInt(step, 10))
	}
	if len(kept) > 0 {
		logf("kept on this machine for when the cluster goes on: step %s", strings.Join(kept, ", "))
	}
}

// GiveBack moves a step of this number's from here into the job's folder.
func (c *copyStore) GiveBack(number int, step int64, job *jailTree, checkpoints string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	round := c.whole()[number][step]
	if round == 0 {
		return fs.ErrNotExist
	}
	inside, err := job.rel(checkpoints)
	if err != nil {
		return err
	}
	if err := c.check(number, step, round); err != nil {
		if gone := c.drop(number, step); gone != nil {
			journalf("a copy of a checkpoint can't be removed: %v", oneLine(gone))
		}
		return err
	}
	if err := removeIn(job.root, filepath.Join(inside, stepName(step))); err != nil {
		return err
	}
	if err := moveFolder(c.files.root, strconv.Itoa(number), job.root, inside, stepName(step)); err != nil {
		return err
	}
	return c.drop(number, step)
}

// check says if the files of a whole copy are still what its list says. KeepOwn only moves them, and what the job wrote
// last may not have been on the disk yet when power failed.
func (c *copyStore) check(number int, step int64, round int) error {
	list, err := c.readList(number, step, round)
	if err != nil {
		return err
	}
	files, err := stepFiles(c.files, c.path(strconv.Itoa(number), stepName(step)))
	if err != nil {
		return err
	}
	sizes := map[string]int64{}
	for _, f := range files {
		sizes[f.Name] = f.Size
	}
	for _, f := range list {
		if size, ok := sizes[f.Name]; !ok || size != f.Size {
			return errors.New("a file of the copy isn't whole")
		}
	}
	if len(files) != len(list) {
		return errors.New("the copy has files that aren't in its list")
	}
	return nil
}

// sortedSteps are the newest `most` of them, in order.
func sortedSteps(steps map[int64]bool, most int) []int64 {
	list := slices.Sorted(maps.Keys(steps))
	if list == nil {
		list = []int64{}
	}
	return list[max(len(list)-most, 0):]
}
