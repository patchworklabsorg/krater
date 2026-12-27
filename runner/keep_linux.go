package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"hash"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"
)

// fileKeep keeps large files in the project's shared folder, for the project's next job on this machine:
//
//	.krater/files/<id>        a file, read-only; its time is the last use
//	.krater/files/<id>.sum    its sum, when Krater doesn't know it
//	.krater/files/<id>.part   one on its way, locked by the runner that brings it
//	.krater/jobs/<number>     what a job uses, locked while its runner is there
//	.krater/room              locked while files come or go
//
// The jobs of the project can write all of it. So nothing here is believed: a file counts when its sum is right, no path
// leads out of the folder (os.Root), and no lock is waited for without end. Other projects never see it.
//
// The machine's store of public models (modelstore.go) is kept in the same way, but in no sandbox: a job sees only the
// files that it uses, in a folder of its own (`view`) that it can't write.
type fileKeep struct {
	shared string // the whole folder, which `most` is for
	inJob  string // where the job sees .krater
	root   *os.Root
	most   int64
	spare  func() int64
	mine   *os.File
	view   string   // of the store: the job's folder on the host with links to its files. Blank: a project's folder
	used   []string // by this job
	store  bool
}

const keepFolder = ".krater"

func openKeep(shared string, most int64, spare func() int64) (closingKeeper, error) {
	k, err := newFileKeep(shared, most, spare)
	if err != nil {
		return nil, err
	}
	return k, nil
}

var (
	roomPatience = 30 * time.Second
	partPatience = time.Minute
	partLook     = time.Second
)

// newFileKeep: with the files that are kept, the shared folder may have `most` bytes in all; `spare` is what may still be
// written on its disk.
func newFileKeep(shared string, most int64, spare func() int64) (*fileKeep, error) {
	top, err := os.OpenRoot(shared)
	if err != nil {
		return nil, err
	}
	defer top.Close()
	if info, err := top.Lstat(keepFolder); err == nil && !info.IsDir() {
		_ = top.Remove(keepFolder)
	}
	if err := top.Mkdir(keepFolder, 0o755); err != nil && !errors.Is(err, fs.ErrExist) {
		return nil, err
	}
	root, err := top.OpenRoot(keepFolder)
	if err != nil {
		return nil, err
	}
	k := &fileKeep{shared: shared, inJob: sharedPath + "/" + keepFolder, root: root, most: most, spare: spare}
	for _, dir := range []string{"files", "jobs"} {
		if err := root.Mkdir(dir, 0o755); err != nil && !errors.Is(err, fs.ErrExist) {
			root.Close()
			return nil, err
		}
	}
	number := make([]byte, 16)
	_, _ = rand.Read(number)
	err = k.withRoom(func() error { // else another runner could take it for one that is over
		mine, err := k.openFile("jobs/"+hex.EncodeToString(number), os.O_RDWR|os.O_CREATE|os.O_EXCL)
		if err != nil {
			return err
		}
		for end := time.Now().Add(time.Second); ; time.Sleep(time.Millisecond) { // the agent tries the locks without the room
			if err = lock(mine); err == nil || time.Now().After(end) {
				break
			}
		}
		k.mine = mine
		return err
	})
	if err != nil {
		root.Close()
		return nil, err
	}
	return k, nil
}

// Close lets go of the files that the job used. The time that they aren't used begins now.
func (k *fileKeep) Close() {
	now := time.Now()
	for _, id := range k.used {
		_ = k.root.Chtimes("files/"+id, now, now)
	}
	_ = k.root.Remove("jobs/" + filepath.Base(k.mine.Name()))
	k.mine.Close()
	k.root.Close()
}

func lock(f *os.File) error { return syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB) }

// openFile opens a regular file and nothing else, and never waits for a FIFO's other end.
func (k *fileKeep) openFile(name string, flags int) (*os.File, error) {
	f, err := k.root.OpenFile(name, flags|syscall.O_NONBLOCK, 0o644)
	if err != nil {
		return nil, err
	}
	if info, err := f.Stat(); err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, errors.Join(err, errNotRegular)
	}
	return f, nil
}

func (k *fileKeep) Link(id string) (string, error) {
	if k.view == "" {
		return k.inJob + "/files/" + id, nil
	}
	// A second name for the same file: it takes no room, and the job sees no other file of the store.
	link := filepath.Join(k.view, id)
	if err := os.Remove(link); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return "", err
	}
	if err := os.Link(filepath.Join(k.shared, keepFolder, "files", id), link); err != nil {
		return "", fmt.Errorf("%w: %w", errNotKept, err)
	}
	return modelsPath + "/" + id, nil
}

func (k *fileKeep) Open(id string) (*os.File, error) { return k.openFile("files/"+id, os.O_RDONLY) }

func (k *fileKeep) Drop(id string) {
	_ = k.root.Remove("files/" + id)
	_ = k.root.Remove("files/" + id + ".sum")
}

// withRoom runs fn while no other runner makes room.
func (k *fileKeep) withRoom(fn func() error) error {
	f, err := k.openFile("room", os.O_RDWR|os.O_CREATE)
	if err != nil {
		return err
	}
	defer f.Close()
	for end := time.Now().Add(roomPatience); lock(f) != nil; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(end) {
			return errors.New("another job holds the kept files")
		}
	}
	return fn()
}

func (k *fileKeep) Use(ids []string) error {
	return k.withRoom(func() error {
		k.used = append(k.used, ids...)
		_, err := k.mine.WriteString(strings.Join(ids, "\n") + "\n")
		return err
	})
}

// Sum is the sum that a file had when it came, without its prefix.
func (k *fileKeep) Sum(f largeFile) string {
	if f.SHA256 != "" {
		return f.SHA256
	}
	s, err := k.openFile("files/"+f.ID+".sum", os.O_RDONLY)
	if err != nil {
		return ""
	}
	defer s.Close()
	text, _ := io.ReadAll(io.LimitReader(s, 100))
	return string(text)
}

func (k *fileKeep) Get(ctx context.Context, f largeFile, fill func(*os.File, int64, hash.Hash) error) (bool, error) {
	if k.isWhole(f) {
		return true, nil
	}
	seen, since := int64(-1), time.Now()
	for {
		part, err := k.part(f)
		if err != nil {
			return false, fmt.Errorf("%w: %w", errNotKept, err)
		}
		if part != nil {
			err := k.finish(f, part, fill)
			part.Close()
			if errors.Is(err, syscall.ENOSPC) || errors.Is(err, syscall.EDQUOT) {
				_ = k.root.Remove("files/" + f.ID + ".part")
				err = fmt.Errorf("%w: %w", errNotKept, err)
			}
			return false, err
		}
		// Another job's runner brings it, or did.
		if k.isWhole(f) {
			return true, nil
		}
		size := int64(-1)
		if info, err := k.root.Lstat("files/" + f.ID + ".part"); err == nil {
			size = info.Size()
		}
		if size != seen {
			seen, since = size, time.Now()
		} else if time.Since(since) > partPatience {
			return false, fmt.Errorf("%w: another job gets it, and gets no further", errNotKept)
		}
		if !waitFor(ctx, partLook) {
			return false, ctx.Err()
		}
	}
}

// isWhole reads the whole file, except one that the job gets a copy of: that is checked as it is copied.
func (k *fileKeep) isWhole(f largeFile) bool {
	in, err := k.Open(f.ID)
	if err != nil {
		return false
	}
	defer in.Close()
	want, sum := k.Sum(f), ""
	if info, err := in.Stat(); err == nil && info.Size() == f.size() && want != "" {
		if sum = want; !f.Own {
			sum, _ = sumAfter(in, f.Prefix)
		}
	}
	if sum == "" || sum != want {
		logf("%s was kept here, but it is damaged now: getting it again", quoted(filepath.Base(f.Path)))
		k.Drop(f.ID)
		return false
	}
	now := time.Now()
	_ = k.root.Chtimes("files/"+f.ID, now, now)
	return true
}

// part is the file that a runner writes to, locked and with its room taken. Nil: another runner has it.
func (k *fileKeep) part(f largeFile) (part *os.File, err error) {
	name := "files/" + f.ID + ".part"
	err = k.withRoom(func() error {
		part, err = k.openFile(name, os.O_RDWR|os.O_CREATE)
		if err != nil {
			return err
		}
		if lock(part) != nil {
			part.Close()
			part = nil
			return nil
		}
		if _, err := k.root.Lstat("files/" + f.ID); err == nil { // it was finished just now
			part.Close()
			part = nil
			return nil
		}
		info, err := part.Stat()
		if err == nil {
			err = k.makeRoom(f.size()-info.Sys().(*syscall.Stat_t).Blocks*512, k.most, k.spare, f.ID)
		}
		if err == nil && f.size() > 0 {
			// Its room is its own from now on, also for the count of another runner. Not every file system can do this.
			const keepSize = 1
			if e := syscall.Fallocate(int(part.Fd()), keepSize, 0, f.size()); errors.Is(e, syscall.ENOSPC) {
				err = e
			}
		}
		if err != nil {
			part.Close()
			part = nil
			_ = k.root.Remove(name)
		}
		return err
	})
	return part, err
}

func (k *fileKeep) finish(f largeFile, part *os.File, fill func(*os.File, int64, hash.Hash) error) error {
	name := "files/" + f.ID
	sum, have := sha256.New(), int64(0)
	if info, err := part.Stat(); err == nil && info.Size() >= int64(len(f.Prefix)) && info.Size() <= f.size() {
		first := make([]byte, len(f.Prefix))
		if _, err := io.ReadFull(part, first); err == nil && string(first) == string(f.Prefix) {
			if n, err := io.Copy(sum, part); err == nil {
				have = int64(len(first)) + n
			}
		}
	}
	if have == 0 {
		sum.Reset()
		if err := part.Truncate(0); err != nil {
			return err
		}
	}
	if _, err := part.Seek(have, io.SeekStart); err != nil {
		return err
	}
	if err := fill(part, have, sum); err != nil {
		if errors.Is(err, errDamagedFile) {
			_ = k.root.Remove(name + ".part")
		}
		return err
	}
	if f.SHA256 == "" {
		s, err := k.openFile(name+".sum", os.O_WRONLY|os.O_CREATE|os.O_TRUNC)
		if err != nil {
			return err
		}
		_, err = s.WriteString(hex.EncodeToString(sum.Sum(nil)))
		if err = errors.Join(err, s.Close()); err != nil {
			return err
		}
	}
	_ = part.Chmod(0o444) // a job that writes to its model by mistake hears it
	return k.root.Rename(name+".part", name)
}

type keptFile struct {
	name  string
	bytes int64
	used  time.Time
}

// makeRoom removes files that no job uses, those unused for longest first, until `need` more bytes fit into `most` of the
// shared folder and into what its disk can `spare`.
func (k *fileKeep) makeRoom(need, most int64, spare func() int64, except string) error {
	if need <= 0 {
		return nil
	}
	used, err := diskUse(k.shared)
	if err != nil {
		return err
	}
	fits := func() bool { return used+need <= most && spare() >= need }
	if fits() {
		return nil
	}
	inUse := k.inUse(true)
	entries, err := fs.ReadDir(k.root.FS(), "files")
	if err != nil {
		return err
	}
	var kept []keptFile
	for _, e := range entries {
		id := strings.TrimSuffix(strings.TrimSuffix(e.Name(), ".part"), ".sum")
		info, err := e.Info()
		if err != nil || k.isLent(info) || inUse[id] || id == except || strings.HasSuffix(e.Name(), ".sum") || !info.Mode().IsRegular() {
			continue
		}
		kept = append(kept, keptFile{e.Name(), info.Sys().(*syscall.Stat_t).Blocks * 512, info.ModTime()})
	}
	slices.SortFunc(kept, func(a, b keptFile) int { return a.used.Compare(b.used) })
	for _, old := range kept {
		if fits() {
			return nil
		}
		if strings.HasSuffix(old.name, ".part") {
			f, err := k.openFile("files/"+old.name, os.O_RDWR)
			if err != nil {
				continue
			}
			busy := lock(f) != nil
			f.Close()
			if busy {
				continue
			}
		}
		k.Drop(old.name)
		used -= old.bytes
	}
	if !fits() {
		return errors.New("the files that jobs use take all the room for them")
	}
	return nil
}

// relieve removes files that no job uses until the shared folder has `aim` bytes: the job's own files go first.
func (k *fileKeep) relieve(aim int64) {
	_ = k.withRoom(func() error { return k.makeRoom(1, aim, func() int64 { return 1 }, "") })
}

// inUse are the files of the jobs whose runner is there. `held`: this has the room, so it may clear up after the others.
func (k *fileKeep) inUse(held bool) map[string]bool {
	ids := map[string]bool{}
	entries, _ := fs.ReadDir(k.root.FS(), "jobs")
	for _, e := range entries {
		name := "jobs/" + e.Name()
		f, err := k.openFile(name, os.O_RDONLY)
		if err != nil {
			continue
		}
		if e.Name() != filepath.Base(k.mine.Name()) && lock(f) == nil {
			if held {
				_ = k.root.Remove(name) // its runner is gone
			}
		} else {
			text, _ := io.ReadAll(io.LimitReader(f, 16<<20))
			for _, id := range strings.Fields(string(text)) {
				ids[id] = true
			}
		}
		f.Close()
	}
	return ids
}

// openStore opens the machine's store of public models: for a job, with its `view`, or for the agent.
func openStore(folder, view string, most int64, spare func() int64) (modelStore, error) {
	k, err := newFileKeep(folder, most, spare)
	if err != nil {
		return nil, err
	}
	k.view, k.store = view, true
	return k, nil
}

func (k *fileKeep) Idle() (map[string]int64, error) {
	idle := map[string]int64{}
	for _, f := range k.idle(false) {
		idle[f.name] = f.bytes
	}
	return idle, nil
}

// idle are the files that no job uses, those unused for longest first, and also parts that nobody brings any more: each
// may hold the room of a whole file. `held`: this has the room.
func (k *fileKeep) idle(held bool) (files []keptFile) {
	inUse := k.inUse(held)
	entries, _ := fs.ReadDir(k.root.FS(), "files")
	for _, e := range entries {
		id, part := strings.CutSuffix(e.Name(), ".part")
		info, err := e.Info()
		if err == nil && sha256Hex.MatchString(id) && !inUse[id] && !k.isLent(info) && info.Mode().IsRegular() && !(part && k.isComing(e.Name())) {
			files = append(files, keptFile{e.Name(), info.Sys().(*syscall.Stat_t).Blocks * 512, info.ModTime()})
		}
	}
	slices.SortFunc(files, func(a, b keptFile) int { return a.used.Compare(b.used) })
	return files
}

// isLent: a job has a name of its own for the file, so to remove this one would free nothing. A project's folder doesn't
// go by that: jobs can write there, and give a file as many names as they like.
func (k *fileKeep) isLent(info fs.FileInfo) bool {
	return k.store && info.Sys().(*syscall.Stat_t).Nlink > 1
}

func (k *fileKeep) Lend(ids []string, view string) (total int64) {
	_ = k.withRoom(func() error {
		for _, id := range ids {
			if !sha256Hex.MatchString(id) {
				continue
			}
			info, err := k.root.Lstat("files/" + id)
			if err != nil || !info.Mode().IsRegular() || os.Link(filepath.Join(k.shared, keepFolder, "files", id), filepath.Join(view, id)) != nil {
				continue
			}
			total += info.Sys().(*syscall.Stat_t).Blocks * 512
		}
		return nil
	})
	return total
}

// isComing: a runner or the agent writes to the part.
func (k *fileKeep) isComing(name string) bool {
	f, err := k.openFile("files/"+name, os.O_RDWR)
	if err != nil {
		return true
	}
	defer f.Close()
	return lock(f) != nil
}

func (k *fileKeep) Forget(which func(id string, unused time.Duration) bool) (count int, err error) {
	err = k.withRoom(func() error {
		for _, f := range k.idle(true) {
			if which(f.name, time.Since(f.used)) {
				k.Drop(f.name)
				count++
			}
		}
		return nil
	})
	return count, err
}

var _ fileKeeper = (*fileKeep)(nil)
