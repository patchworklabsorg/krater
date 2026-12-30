package main

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"syscall"
	"time"
)

// diskWatch keeps one job from filling the machine's disk. A normal user can't set a quota, so it looks every few
// seconds, and a job that writes fast goes over its limit before it is stopped. The reserve is for that.
type diskWatch struct {
	limits Limits
	folder string // the job's folder: data and work are its own
	shared string // the project's shared folder on this machine's disk, or blank
	// relieve removes what is only kept there for later jobs, down to so many bytes. Optional.
	relieve func(aim int64)
	models  bool // the folder also has the job's links to files of the machine's store
	box     cgroup
	stop    func(StopRequest)
	kill    func()

	// What the last count of the job's own files found, for its metrics (use).
	used    atomic.Int64
	counted atomic.Bool
}

var (
	errUncounted = errors.New("its files can't be counted")
	errHidden    = errors.New("one of its programs hides its open files from this machine (such as ssh-agent, or a program that nobody may read)")
	// errShared is not the fault of the job that meets it: another job of its project may have filled the folder.
	errShared = errors.New("the project's shared folder is full, or its files can't be counted")
)

// run ends with the job, not with the stop: a job can go on writing while it is asked to end.
func (w *diskWatch) run(done <-chan struct{}) {
	go w.watchSpace(done)
	for {
		select {
		case <-done:
			return
		case <-time.After(20 * time.Second):
		}
		if why := w.ownFault(); why != "" { // its own doing: it ends here, and doesn't go on to fill the next machine
			w.stop(StopRequest{Why: why})
		} else if err := w.checkShared(); err != nil {
			journalf("%v", err)
			w.stop(StopRequest{Why: "stopping the command: " + errShared.Error(), Interrupted: true, Shared: true})
		}
	}
}

// watchSpace doesn't count: that can take a minute, and a disk can fill up in that time. The job is asked to stop first,
// and then counted to see whose fault it was.
func (w *diskWatch) watchSpace(done <-chan struct{}) {
	stopped := false
	for {
		select {
		case <-done:
			return
		case <-time.After(time.Second):
		}
		if !stopped && w.freeBelow(w.limits.DiskReserve) {
			stopped = true
			fault := make(chan string, 1)
			w.stop(StopRequest{Why: "stopping the command: this machine's disk is almost full", Interrupted: true,
				Fault: func() string { return <-fault }})
			go func() { fault <- w.ownFault() }()
		}
		if stopped && w.freeBelow(w.limits.DiskReserve/2) {
			logf("the disk is filling up fast: ending the command at once")
			w.kill()
			return
		}
	}
}

func (w *diskWatch) freeBelow(reserve int64) bool {
	for _, path := range []string{w.folder, w.shared} {
		var st syscall.Statfs_t
		if path == "" || syscall.Statfs(path, &st) != nil {
			continue
		}
		if int64(st.Bavail)*int64(st.Bsize) < reserve || (st.Files > 0 && st.Ffree < minFreeFiles) {
			return true
		}
	}
	return false
}

// ownFault is why the job must end for what it wrote in its own folders, or blank.
func (w *diskWatch) ownFault() string {
	folders := []string{filepath.Join(w.folder, "data"), filepath.Join(w.folder, "work")}
	if models := filepath.Join(w.folder, "models"); w.models {
		folders = append(folders, models) // its model counts, as where it is in the job's own folder
	}
	used, err := diskUse(folders...)
	if err == nil {
		var deleted int64
		deleted, err = deletedButOpen(w.box, w.folder)
		used += deleted
	}
	if err == nil {
		w.used.Store(used)
		w.counted.Store(true)
	}
	switch {
	case errors.Is(err, errHidden):
		return "stopping the command: " + errHidden.Error()
	case err != nil:
		journalf("%v", err)
		return "stopping the command: " + errUncounted.Error()
	case used > w.limits.DiskBytes:
		return fmt.Sprintf("stopping the command: its files take %d GB, and it asked for %d GB of disk", used>>30, w.limits.DiskBytes>>30)
	}
	return ""
}

// use is the job's disk by the last count, and what it may take. It counts nothing itself.
func (w *diskWatch) use() (used, total int64, ok bool) {
	return w.used.Load(), w.limits.DiskBytes, w.counted.Load()
}

// checkShared: the shared folder has one limit for all jobs of the project together.
func (w *diskWatch) checkShared() error {
	if w.shared == "" {
		return nil
	}
	used, err := diskUse(w.shared)
	if err == nil && w.relieve != nil && used > w.limits.SharedBytes/10*9 {
		w.relieve(w.limits.SharedBytes / 10 * 8)
		used, err = diskUse(w.shared)
	}
	if err != nil {
		return fmt.Errorf("%w: %w", errShared, err)
	}
	if used > w.limits.SharedBytes {
		return fmt.Errorf("%w: %d MB of %d", errShared, used>>20, w.limits.SharedBytes>>20)
	}
	return nil
}

var countPatience = time.Minute // a variable for the tests

const maxFolderDepth = 500

// diskUse counts the space that the files in some folders take. A job can write there meanwhile, so nothing leads outside
// (os.Root). A folder that its owner may not open is given that right first: else it would be a place to hide files in.
func diskUse(paths ...string) (int64, error) {
	c := counting{end: time.Now().Add(countPatience), linked: map[uint64]bool{}}
	for _, path := range paths {
		if err := os.Chmod(path, 0o700); err != nil { // the runner's own folder, which the job can take rights from
			return 0, fmt.Errorf("%w: %w", errUncounted, err)
		}
		root, err := os.OpenRoot(path)
		if err == nil {
			err = c.folder(root, 0)
		}
		if err != nil {
			return 0, fmt.Errorf("%w: %w", errUncounted, err)
		}
	}
	return c.total, nil
}

type counting struct {
	end    time.Time
	total  int64
	linked map[uint64]bool // files with more than one name that were counted
}

func (c *counting) folder(dir *os.Root, depth int) error {
	defer dir.Close()
	if depth > maxFolderDepth {
		return errors.New("its folders are too deep")
	}
	list, err := dir.Open(".")
	if err != nil {
		return err
	}
	defer list.Close()
	for {
		names, err := list.Readdirnames(1000)
		for _, name := range names {
			if err := c.entry(dir, name, depth); err != nil && !errors.Is(err, fs.ErrNotExist) { // one that went away meanwhile
				return err
			}
		}
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
		if time.Now().After(c.end) {
			return errors.New("there are too many")
		}
	}
}

func (c *counting) entry(dir *os.Root, name string, depth int) error {
	info, err := dir.Lstat(name)
	if err != nil {
		return err
	}
	st := info.Sys().(*syscall.Stat_t)
	if !info.IsDir() && st.Nlink > 1 {
		if c.linked[st.Ino] {
			return nil
		}
		c.linked[st.Ino] = true
	}
	c.total += st.Blocks * 512
	if !info.IsDir() {
		return nil
	}
	if perm := info.Mode().Perm(); perm&0o500 != 0o500 {
		if err := dir.Chmod(name, perm|0o700); err != nil {
			return err
		}
	}
	child, err := dir.OpenRoot(name)
	if errors.Is(err, syscall.ENOTDIR) { // something else has its name by now
		return nil
	}
	if err != nil {
		return err
	}
	return c.folder(child, depth+1)
}

// hiddenPatience is how long one count waits in all for programs that show their open files a moment later.
const hiddenPatience = time.Second

// threadFiles lists what a thread has open. The kernel keeps that from all but root for a program that nobody may read, but
// also for a moment when any program starts another one in its place, and from when a thread gives up its memory at its
// end. Such a thread has no files any more, or is about to close them, so it hides nothing.
func threadFiles(thread string, patience *time.Duration) ([]fs.DirEntry, error) {
	const pause = 20 * time.Millisecond
	for {
		files, err := os.ReadDir(thread + "/fd")
		switch {
		case err == nil || noThread(err):
			return files, nil
		case !errors.Is(err, fs.ErrPermission):
			return nil, fmt.Errorf("%w: %w", errUncounted, err)
		case ending(thread):
			return nil, nil
		case *patience <= 0:
			return nil, errHidden
		}
		*patience -= pause
		time.Sleep(pause)
	}
}

func noThread(err error) bool { return errors.Is(err, fs.ErrNotExist) || errors.Is(err, syscall.ESRCH) }

// ending says whether a thread has given up its memory. Everybody may read that, also of a program that hides its files.
func ending(thread string) bool {
	status, err := os.ReadFile(thread + "/status")
	if err != nil {
		return noThread(err)
	}
	return !strings.Contains(string(status), "\nVmSize:")
}

// deletedButOpen counts files without a name that the job still has open or mapped: they take space that no folder
// shows. One that is on its way between two programs, in a message of a Unix socket, is in neither list and isn't
// counted.
func deletedButOpen(box cgroup, folder string) (int64, error) {
	pids, err := box.pids()
	if err != nil {
		return 0, err
	}
	var disk syscall.Stat_t
	if err := syscall.Stat(folder, &disk); err != nil {
		return 0, err
	}
	sizes := map[uint64]int64{}
	device := fmt.Sprintf("%02x:%02x", (disk.Dev>>8)&0xfff, (disk.Dev&0xff)|((disk.Dev>>12)&0xfff00))
	patience := hiddenPatience
	for _, pid := range pids {
		var maps []byte // one list for all threads, but one that ended shows none
		// Threads can have open files of their own.
		threads, err := filepath.Glob(procFile(pid, "task/*"))
		if err != nil {
			return 0, err
		}
		for _, thread := range threads {
			files, err := threadFiles(thread, &patience)
			if err != nil {
				return 0, err
			}
			for _, f := range files {
				var st syscall.Stat_t
				if syscall.Stat(thread+"/fd/"+f.Name(), &st) == nil && st.Nlink == 0 && st.Dev == disk.Dev &&
					st.Mode&syscall.S_IFMT == syscall.S_IFREG {
					sizes[st.Ino] = max(sizes[st.Ino], st.Blocks*512)
				}
			}
			if len(maps) == 0 {
				maps, _ = os.ReadFile(thread + "/maps")
			}
		}
		for _, line := range strings.Split(string(maps), "\n") {
			f := strings.Fields(line)
			if len(f) < 7 || f[len(f)-1] != "(deleted)" || f[3] != device {
				continue
			}
			var from, to, offset int64
			_, _ = fmt.Sscanf(f[0]+" "+f[2], "%x-%x %x", &from, &to, &offset)
			inode, _ := strconv.ParseUint(f[4], 10, 64)
			sizes[inode] = max(sizes[inode], offset+to-from)
		}
	}
	var total int64
	for _, n := range sizes {
		total += n
	}
	return total, nil
}
