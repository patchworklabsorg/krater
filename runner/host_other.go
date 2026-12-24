//go:build !linux

package main

import (
	"os"
	"path/filepath"
)

// hostCommand: the subcommands a machine's agent uses exist on Linux only.
func hostCommand(name string, _ []string) int {
	logf("%s runs on Linux only", name)
	return SetupFailed
}

func moveFolder(from *os.Root, fromDir string, to *os.Root, toDir, name string) error {
	return os.Rename(filepath.Join(from.Name(), fromDir, name), filepath.Join(to.Name(), toDir, name))
}

func freeBytes(string) int64 { return 1 << 40 }
