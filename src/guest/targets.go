package main

import (
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

const tools = "/.sbx-runtime"

func sandboxID(passwd string) (int, int, error) {
	var uid, gid int
	for line := range strings.Lines(passwd) {
		fields := strings.Split(line, ":")
		if fields[0] != "sandbox" {
			continue
		}
		if uid != 0 || len(fields) != 7 || fields[5] != "/home/sandbox" {
			return 0, 0, invalid
		}
		u, errU := strconv.ParseUint(fields[2], 10, 32)
		g, errG := strconv.ParseUint(fields[3], 10, 32)
		if errU != nil || errG != nil || u == 0 || g == 0 || u == 0xffffffff || g == 0xffffffff {
			return 0, 0, invalid
		}
		uid, gid = int(u), int(g)
	}
	if uid == 0 {
		return 0, 0, invalid
	}
	return uid, gid, nil
}

// Inspect only an unattached snapshot under the VM's admission lock. No task
// can modify this tree between the component checks and runc's mount setup.
func checkTargets(root string, grants []share, previous map[string]string) error {
	for _, p := range []string{tools, workspace, "/proc", "/dev", "/sys", "/etc/passwd", "/etc/hosts", "/etc/resolv.conf", agentSocket} {
		if err := checkPath(root, p, false); err != nil {
			return err
		}
	}
	for _, grant := range grants {
		p := grant.Destination
		if err := checkPath(root, p, true); err != nil {
			return err
		}
		info, err := os.Lstat(root + p)
		if os.IsNotExist(err) && previous[p] == "" {
			continue
		}
		if err != nil || previous[p] != grant.Kind || info.IsDir() != (grant.Kind == "directory") || info.Mode().Perm()&0022 != 0 ||
			info.Mode()&(os.ModeSetuid|os.ModeSetgid|os.ModeSticky) != 0 || info.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) {
			return unsafeMount
		}
		if info.IsDir() {
			entries, err := os.ReadDir(root + p)
			if err != nil || len(entries) != 0 {
				return unsafeMount
			}
		} else if !info.Mode().IsRegular() || info.Size() != 0 || info.Sys().(*syscall.Stat_t).Nlink != 1 {
			return unsafeMount
		}
		var names [256]byte
		size, err := unix.Listxattr(root+p, names[:])
		// APFS can attach provenance even to newly created empty files.
		if err != nil || size != 0 && !(runtime.GOOS == "darwin" && string(names[:size]) == "com.apple.provenance\x00") {
			return unsafeMount
		}
	}
	if len(grants) == 0 {
		return nil
	}
	links := map[string]string{}
	if err := filepath.WalkDir(root, func(name string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.Type()&os.ModeSymlink != 0 {
			target, err := os.Readlink(name)
			if err != nil {
				return err
			}
			links[strings.TrimPrefix(name, root)] = target
		}
		return nil
	}); err != nil {
		return err
	}
	// Resolve symlinks before '..', including dangling links that would only
	// become usable when a mount exposes the reviewed host path.
	for name, target := range links {
		parent := path.Dir(name)
		parts := strings.Split(target, "/")
		if path.IsAbs(target) {
			parent = "/"
		}
		for hops := 0; len(parts) > 0 && hops < 40; {
			parent = path.Join(parent, parts[0])
			parts = parts[1:]
			for _, g := range grants {
				if parent == g.Destination || (len(parts) == 0 && parent != "/" && strings.HasPrefix(g.Destination, parent+"/")) {
					return unsafeMount
				}
			}
			if next, ok := links[parent]; ok {
				hops++
				parent = path.Dir(parent)
				if path.IsAbs(next) {
					parent = "/"
				}
				parts = append(strings.Split(next, "/"), parts...)
			}
		}
	}
	return nil
}

func checkPath(root, p string, private bool) error {
	current := root
	for part := range strings.SplitSeq(p[1:], "/") {
		current += "/" + part
		info, err := os.Lstat(current)
		if os.IsNotExist(err) {
			return nil
		}
		if err != nil || info.Mode()&os.ModeSymlink != 0 {
			return unsafeMount
		}
		if current != root+p && (!info.IsDir() || private && info.Mode().Perm()&0022 != 0) {
			return unsafeMount
		}
	}
	return nil
}
