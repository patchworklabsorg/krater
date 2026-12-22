package main

import (
	"encoding/json"
	"slices"
	"testing"
)

func TestTheSeccompProfileLeavesOutWhatOpensTheKernel(t *testing.T) {
	var names []string
	if err := json.Unmarshal(seccompAllow, &names); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"mount", "umount", "umount2", "move_mount", "open_tree", "fsopen", "fsmount", "mount_setattr",
		"pivot_root", "chroot", "unshare", "setns", "clone", "clone3", "socket", "ptrace", "seccomp", "bpf", "perf_event_open",
		"io_uring_setup", "io_uring_enter", "io_uring_register", "keyctl", "add_key", "request_key", "userfaultfd",
		"vmsplice", "name_to_handle_at", "open_by_handle_at", "process_vm_readv", "process_vm_writev", "pidfd_getfd",
		"kexec_load", "init_module", "finit_module", "delete_module", "reboot", "syslog", "acct", "swapon", "quotactl",
		"modify_ldt", "iopl", "ioperm", "settimeofday", "clock_settime", "adjtimex", "clock_adjtime", "sethostname",
		"setdomainname", "socketcall", "ipc", "fanotify_init", "personality", "kcmp", "lookup_dcookie",
		"prctl", "io_setup", "io_submit"} {
		if slices.Contains(names, name) {
			t.Errorf("%s is allowed outright", name)
		}
	}
	for _, name := range []string{"execve", "futex", "mmap", "rseq", "membarrier", "statx", "epoll_pwait2", "ioctl"} {
		if !slices.Contains(names, name) {
			t.Errorf("%s is missing: ordinary programs need it", name)
		}
	}
}

func TestTheSeccompProfileKnowsItsMachinesOnly(t *testing.T) {
	for _, arch := range []string{"amd64", "arm64"} {
		var p struct{ Architectures []string }
		data, err := seccompProfile(arch)
		if err != nil || json.Unmarshal(data, &p) != nil || len(p.Architectures) != 1 {
			t.Errorf("%s: %v %v", arch, p, err)
		}
	}
	if _, err := seccompProfile("riscv64"); err == nil {
		t.Error("a machine without a profile was accepted")
	}
}
