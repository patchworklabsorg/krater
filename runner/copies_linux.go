package main

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

// moveFolder moves the folder `name` from one folder to another on the same disk. A job could write in one of the two, so
// both are opened inside their roots and named by their open files: a link in place of either leads nowhere else.
func moveFolder(from *os.Root, fromDir string, to *os.Root, toDir, name string) error {
	info, err := from.Lstat(filepath.Join(fromDir, name))
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return errors.New("it is no folder")
	}
	if err := from.Chmod(filepath.Join(fromDir, name), 0o700); err != nil { // else it can't be moved
		return err
	}
	a, err := from.Open(fromDir)
	if err != nil {
		return err
	}
	defer a.Close()
	b, err := to.Open(toDir)
	if err != nil {
		return err
	}
	defer b.Close()
	return syscall.Renameat(int(a.Fd()), name, int(b.Fd()), name)
}

func freeBytes(dir string) int64 {
	var st syscall.Statfs_t
	if syscall.Statfs(dir, &st) != nil {
		return 0
	}
	return int64(st.Bavail) * int64(st.Bsize)
}
