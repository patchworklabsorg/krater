//go:build !linux

package main

// hostCommand: the subcommands a machine's agent uses exist on Linux only.
func hostCommand(name string, _ []string) int {
	logf("%s runs on Linux only", name)
	return SetupFailed
}
