package main

import (
	_ "embed"
	"encoding/json"
	"fmt"
)

// seccompAllow names every system call a job may make; all others fail with EPERM. It is an allow list, so what a new
// kernel adds is refused until someone reads about it. Left out on purpose, although Apptainer's own profile has some
// of them: mount and its new API, unshare, setns, ptrace, seccomp, bpf, io_uring, keyctl, perf_event_open,
// userfaultfd, vmsplice, name_to_handle_at, process_vm_readv, reboot, syslog.
//
//go:embed seccomp_allow.json
var seccompAllow []byte

type seccompArg struct {
	Index    uint   `json:"index"`
	Value    uint64 `json:"value"`
	ValueTwo uint64 `json:"valueTwo"`
	Op       string `json:"op"`
}

type seccompRule struct {
	Names  []string     `json:"names"`
	Action string       `json:"action"`
	Args   []seccompArg `json:"args,omitempty"`
}

// cloneNamespaces are the clone flags that make a namespace (CLONE_NEWNS, NEWCGROUP, NEWUTS, NEWIPC, NEWUSER, NEWPID,
// NEWNET, NEWTIME).
const cloneNamespaces = 0x7E020080

// seccompProfile is the filter in the form that `apptainer --security seccomp:<file>` reads.
func seccompProfile(goarch string) ([]byte, error) {
	// Only the machine's own instruction set: the filter kills a process that calls the kernel through another (32-bit).
	arch := map[string]string{"amd64": "SCMP_ARCH_X86_64", "arm64": "SCMP_ARCH_AARCH64"}[goarch]
	if arch == "" {
		return nil, fmt.Errorf("no seccomp profile for %s", goarch)
	}
	var names []string
	if err := json.Unmarshal(seccompAllow, &names); err != nil {
		return nil, err
	}
	const allow, notThere, coreLimitNumber = "SCMP_ACT_ALLOW", "SCMP_ACT_TRACE", 4
	equal := func(index uint, value uint64) seccompArg {
		return seccompArg{Index: index, Value: value, Op: "SCMP_CMP_EQ"}
	}
	rules := []seccompRule{
		{Names: names, Action: allow},
		// Threads and children, but no namespaces.
		{Names: []string{"clone"}, Action: allow, Args: []seccompArg{{0, cloneNamespaces, 0, "SCMP_CMP_MASKED_EQ"}}},
		// clone3 takes its flags in memory, where a filter can't read them. It must fail with ENOSYS, so that the C
		// library falls back to clone: with EPERM no program could start a thread. TRACE does that while nobody traces,
		// and nobody can, because ptrace and seccomp are refused.
		// The other two are new forms of older calls, with set-user-ID bits where the service's own filter can't see them.
		// The io_ calls take from a number that the whole machine shares: programs that try them have another way.
		// No limit for core dumps: with EPERM gpg wouldn't start.
		{Names: []string{"clone3", "fchmodat2", "openat2", "io_setup", "io_destroy", "io_getevents", "io_pgetevents", "io_submit",
			"io_cancel"}, Action: notThere},
		{Names: []string{"setrlimit"}, Action: notThere, Args: []seccompArg{equal(0, coreLimitNumber)}},
		{Names: []string{"prlimit64"}, Action: notThere, Args: []seccompArg{equal(1, coreLimitNumber), {2, 0, 0, "SCMP_CMP_NE"}}},
		{Names: []string{"socketpair"}, Action: allow, Args: []seccompArg{equal(0, 1)}},
		// Reading any limit.
		{Names: []string{"prlimit64"}, Action: allow, Args: []seccompArg{equal(2, 0)}},
	}
	// Changing any but the one for core dumps (4): net-stage sets that, and lower than it a crash would start the
	// machine's crash handler, as root, on what the job left behind. Each number by itself: the filter compares 64 bits
	// where the kernel looks at 32, so "not 4" would let 4 + 2^32 through.
	for limit := range uint64(16) {
		if limit != coreLimitNumber {
			rules = append(rules, seccompRule{Names: []string{"setrlimit"}, Action: allow, Args: []seccompArg{equal(0, limit)}},
				seccompRule{Names: []string{"prlimit64"}, Action: allow, Args: []seccompArg{equal(1, limit)}})
		}
	}
	// All that a program may set about itself but PR_SET_DUMPABLE (4): with it a program would hide its open files from the
	// runner, which must count them. The last two are the kernel's options with a name for a number.
	options := []uint64{0x53564d41, 0x59616d61}
	for option := uint64(1); option < 100; option++ {
		if option != 4 {
			options = append(options, option)
		}
	}
	for _, option := range options {
		rules = append(rules, seccompRule{Names: []string{"prctl"}, Action: allow, Args: []seccompArg{equal(0, option)}})
	}
	for _, family := range []uint64{1, 2, 10} { // AF_UNIX, AF_INET, AF_INET6
		rules = append(rules, seccompRule{Names: []string{"socket"}, Action: allow, Args: []seccompArg{equal(0, family)}})
	}
	// AF_NETLINK, only to read interfaces and routes (getifaddrs): not nftables or the kernel's other services.
	rules = append(rules, seccompRule{Names: []string{"socket"}, Action: allow, Args: []seccompArg{equal(0, 16), equal(2, 0)}})
	return json.Marshal(map[string]any{
		"defaultAction": "SCMP_ACT_ERRNO", "architectures": []string{arch}, "syscalls": rules,
	})
}
