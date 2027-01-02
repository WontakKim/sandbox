package config

import (
	"errors"
	"os"
	"path/filepath"
	"strings"

	"golang.org/x/sys/unix"
)

// Route includes links and directories traversed before .., not just final ancestors.
type Source struct {
	Path, Literal string
	Identity      Identity
	Directory     bool
	Route         []Identity
}

type access int

const (
	readOnly access = iota
	writable
	agentSocket
	skillMarker
)

var (
	unsafeSource = errors.New("cannot verify host source; check ownership, permissions, links and special files")
	broken       = errors.New("broken or looping symbolic link")
)

func regular(st unix.Stat_t) bool {
	return st.Mode&unix.S_IFMT == unix.S_IFREG && st.Nlink == 1 && owned(st) && st.Mode&0400 != 0
}

func safeLink(st unix.Stat_t) bool { return st.Uid == uint32(os.Geteuid()) && st.Nlink == 1 }

func (p Project) source(name string, mode access) (Source, error) {
	var result Source
	if !filepath.IsAbs(name) || name == "/" || filepath.Clean(name) != name {
		return Source{}, unsafeSource
	}
	var state unix.Stat_t
	if err := unix.Lstat(p.Home+"/.sbx", &state); err != nil && err != unix.ENOENT {
		return Source{}, unsafeSource
	}
	pending := strings.Split(name[1:], "/")
	parent := "/"
	links, inLink := 0, 0
	for len(pending) > 0 {
		part := pending[0]
		pending = pending[1:]
		if mode == skillMarker && part == ".." && parent == filepath.Dir(name) {
			return Source{}, unsafeSource
		}
		path := filepath.Join(parent, part)
		var st unix.Stat_t
		if err := unix.Lstat(path, &st); err != nil {
			if err == unix.ENOENT {
				if inLink > 0 {
					return Source{}, broken
				}
				return Source{}, unix.ENOENT
			}
			return Source{}, unsafeSource
		}
		if inLink > 0 {
			inLink--
		}
		if id(st) == p.Identity || id(st) == id(state) {
			return Source{}, unsafeSource
		}
		result.Route = append(result.Route, id(st))
		kind := st.Mode & unix.S_IFMT
		if kind == unix.S_IFLNK {
			if (mode != readOnly && mode != skillMarker) || !safeLink(st) || overlaps(path, p.Home) && len(path) <= len(p.Home) {
				return Source{}, unsafeSource
			}
			links++
			if links > 40 {
				return Source{}, broken
			}
			target, err := os.Readlink(path)
			if err != nil {
				return Source{}, changed
			}
			if filepath.IsAbs(target) {
				if mode == skillMarker {
					return Source{}, unsafeSource
				}
				parent = "/"
			}
			parts := strings.Split(target, "/")
			inLink += len(parts)
			pending = append(parts, pending...)
			continue
		}
		if len(pending) == 0 {
			result.Literal = name
			result.Path = path
			result.Identity = id(st)
			result.Directory = kind == unix.S_IFDIR
			result.Route = result.Route[:len(result.Route)-1]
			if overlaps(path, p.Path) || overlaps(path, p.Home+"/.sbx") || !validMountPath(path) {
				return Source{}, unsafeSource
			}
			if err := result.validate(st, mode); err != nil {
				return Source{}, err
			}
			return result, nil
		}
		if kind != unix.S_IFDIR {
			return Source{}, unsafeSource
		}
		if st.Uid == 0 && path != p.Home && !strings.HasPrefix(path, p.Home+"/") {
			if st.Mode&0022 != 0 && st.Mode&unix.S_ISVTX == 0 {
				return Source{}, unsafeSource
			}
		} else if !owned(st) || st.Mode&0100 == 0 {
			return Source{}, unsafeSource
		}
		parent = path
	}
	return Source{}, unsafeSource
}

func (s Source) validate(st unix.Stat_t, mode access) error {
	if mode == agentSocket {
		if st.Mode&unix.S_IFMT != unix.S_IFSOCK || !safeLink(st) {
			return unsafeSource
		}
		return nil
	}
	if s.Directory {
		if !owned(st) || st.Mode&0500 != 0500 {
			return unsafeSource
		}
	} else if !regular(st) {
		return unsafeSource
	}
	if mode == writable && (st.Mode&0200 == 0 || unix.Access(s.Path, unix.W_OK) != nil) {
		return unsafeSource
	}
	fd, err := unix.Open(s.Path, unix.O_RDONLY|unix.O_NONBLOCK|unix.O_CLOEXEC|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return unsafeSource
	}
	defer unix.Close(fd)
	var check unix.Stat_t
	if unix.Fstat(fd, &check) != nil || !unchanged(check, st) || !canonical(fd, s.Path) {
		return changed
	}
	return nil
}

func (s Source) scan(write bool) error {
	fd, st, err := directory(s.Path, true)
	if err != nil {
		return unsafeSource
	}
	if id(st) != s.Identity {
		unix.Close(fd)
		return changed
	}
	return scanTree(fd, st, write)
}

func scanTree(fd int, st unix.Stat_t, write bool) error {
	dir := os.NewFile(uintptr(fd), "share")
	defer dir.Close()
	if !owned(st) || st.Mode&0500 != 0500 {
		return unsafeSource
	}
	names, err := dir.Readdirnames(-1)
	if err != nil {
		return unsafeSource
	}
	for _, name := range names {
		child, err := entry(fd, name)
		if err != nil {
			return changed
		}
		switch child.Mode & unix.S_IFMT {
		case unix.S_IFDIR:
			sub, err := unix.Openat(fd, name, unix.O_RDONLY|unix.O_CLOEXEC|unix.O_NOFOLLOW|unix.O_DIRECTORY, 0)
			if err != nil {
				return unsafeSource
			}
			var check unix.Stat_t
			if unix.Fstat(sub, &check) != nil || !unchanged(child, check) {
				unix.Close(sub)
				return changed
			}
			if err := scanTree(sub, check, write); err != nil {
				return err
			}
		case unix.S_IFLNK:
			if write || !safeLink(child) {
				return unsafeSource
			}
		default:
			if !regular(child) {
				return unsafeSource
			}
		}
	}
	var after unix.Stat_t
	if unix.Fstat(fd, &after) != nil || !unchanged(st, after) {
		return changed
	}
	return nil
}
