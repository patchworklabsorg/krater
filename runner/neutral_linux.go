package main

import (
	"errors"
	"fmt"
	"os"
	"os/user"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
)

// What a job can read about the machine. The kernel shows every program the source of each mount, and Apptainer leaves
// its settings in the environment of its own process: so the job sees where its folders are on the host, on what disk,
// and of what kind. That can name the machine, its user or its site. Nothing hides it, so it must say nothing.

// neutralRoot holds all that a job can see the path of.
const neutralRoot = "/var/lib/krater-agent"

// stagingRoot is where the folder of staging's agent really is. Its service shows it at neutralRoot, but the kernel says
// where a mount comes from (docs/compute/partner.md "Shared with staging"). It names only Krater, too.
const stagingRoot = neutralRoot + "-staging"

// privateNames are the machine's and its user's.
func privateNames() []string {
	var names []string
	add := func(name string) {
		if name = strings.ToLower(name); name != "" && !slices.Contains(names, name) {
			names = append(names, name)
		}
	}
	host, _ := os.Hostname()
	add(host)
	short, _, _ := strings.Cut(host, ".")
	add(short)
	if u, err := user.Current(); err == nil {
		add(u.Username)
	}
	return names
}

// tellsNothing are names that half of all machines have, or that are Krater's own.
func tellsNothing(name string) bool {
	return strings.HasPrefix(name, "krater") || slices.Contains([]string{"localhost", "ubuntu", "debian", "root"}, name)
}

// hasName says if a text has one of the names. A short name can be a part of any word, so it counts only as a whole part
// of a path.
func hasName(text string, names []string) bool {
	text = strings.ReplaceAll(strings.ToLower(text), "--", "-") // a disk's name has each dash twice
	parts := strings.FieldsFunc(text, func(r rune) bool { return strings.ContainsRune("/:,=\" \t\n\x00", r) })
	return slices.ContainsFunc(names, func(name string) bool {
		return !tellsNothing(name) && (slices.Contains(parts, name) || (len(name) > 3 && strings.Contains(text, name)))
	})
}

// checkPath says if a job may see a path of the host's.
func checkPath(path string, names []string) error {
	switch {
	case !plainPath.MatchString(path) || filepath.Clean(path) != path: // Apptainer takes binds as lists with : and ,
		return fmt.Errorf("%s has a character that can't be used here", path)
	case !strings.HasPrefix(path, neutralRoot+"/"):
		return fmt.Errorf("%s isn't below %s, and the job would see where it is", path, neutralRoot)
	case slices.ContainsFunc(strings.Split(strings.ToLower(path), "/"), func(part string) bool {
		return slices.Contains(names, part) && !tellsNothing(part)
	}):
		return errors.New("a folder's path has the name of this machine or its user, and the job would see it")
	}
	return nil
}

var (
	// Of local disks and the kernel. A network's file system shows its server.
	localMounts = []string{"ext4", "xfs", "btrfs", "f2fs", "zfs", "tmpfs", "devtmpfs", "overlay", "proc", "mqueue", "devpts",
		"squashfs", "fuse.squashfuse_ll"}
	addressLikeSource = regexp.MustCompile(`:|//|\b\d{1,3}(\.\d{1,3}){3}\b`)
	addressInOptions  = regexp.MustCompile(`addr=|\b\d{1,3}(\.\d{1,3}){3}\b`)
)

type mountLine struct{ device, root, at, options, kind, source, super string }

func readMounts(mountinfo string) ([]mountLine, error) {
	var out []mountLine
	for _, line := range strings.Split(strings.TrimSpace(mountinfo), "\n") {
		mount, disk, ok := strings.Cut(line, " - ")
		f, d := strings.Fields(mount), strings.Fields(disk)
		if !ok || len(f) < 6 || len(d) < 3 {
			return nil, errors.New("the mounts can't be read")
		}
		out = append(out, mountLine{device: f[2], root: unescapeMount(f[3]), at: unescapeMount(f[4]), options: f[5], kind: d[0], source: d[1], super: d[2]})
	}
	return out, nil
}

// tells is what a mount says about the site, or blank.
func (m mountLine) tells() string {
	if !slices.Contains(localMounts, m.kind) {
		return m.at + " is on a file system that isn't a local disk's: " + m.kind
	}
	if addressLikeSource.MatchString(m.source) || addressInOptions.MatchString(m.super) {
		return m.at + " shows an address of its disk"
	}
	return ""
}

// tellingMounts looks at all of a sandbox's mounts from outside. `from` has where on the host those of the runner's are
// from: the kernel's own path to it can be another one, when the folder is itself a mount.
func tellingMounts(mountinfo string, from map[string]string, names []string) []string {
	mounts, err := readMounts(mountinfo)
	if err != nil {
		return []string{err.Error()}
	}
	var wrong []string
	for _, m := range mounts {
		if why := m.tells(); why != "" {
			wrong = append(wrong, why)
		}
		path, ours := from[m.at]
		root := strings.TrimPrefix(m.root, "/@") // Btrfs has its root in a folder @
		if ours && !strings.HasSuffix(path, root) && !strings.HasSuffix(strings.Replace(path, neutralRoot+"/", stagingRoot+"/", 1), root) {
			wrong = append(wrong, m.at+" shows another path on this machine than "+path)
		}
		if hasName(m.root+" "+m.source+" "+m.super, names) {
			wrong = append(wrong, m.at+" shows the name of this machine or its user")
		}
	}
	return wrong
}
