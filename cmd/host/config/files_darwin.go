package config

/*
#include <fcntl.h>
static int canonicalPath(int fd, char *path) { return fcntl(fd, F_GETPATH, path); }
*/
import "C"

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"unicode/utf8"

	"golang.org/x/sys/unix"
)

type Identity struct {
	Device int32
	Inode  uint64
}

func id(st unix.Stat_t) Identity { return Identity{st.Dev, st.Ino} }
func owned(st unix.Stat_t) bool  { return st.Uid == uint32(os.Geteuid()) && st.Mode&0022 == 0 }
func unchanged(a, b unix.Stat_t) bool {
	return id(a) == id(b) && a.Ctim == b.Ctim && a.Mtim == b.Mtim && a.Size == b.Size
}

func canonical(fd int, name string) bool {
	var buf [unix.PathMax]C.char
	return C.canonicalPath(C.int(fd), &buf[0]) == 0 && C.GoString(&buf[0]) == name
}

var changed = errors.New("host inputs changed during setup; review the changes and retry")

func directory(name string, private bool) (int, unix.Stat_t, error) {
	var st unix.Stat_t
	if !filepath.IsAbs(name) || filepath.Clean(name) != name || !utf8.ValidString(name) {
		return -1, st, errors.New("expected a canonical absolute directory")
	}
	fd, err := unix.Open(name, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return -1, st, err
	}
	if err = unix.Fstat(fd, &st); err != nil || !canonical(fd, name) || private && !owned(st) {
		unix.Close(fd)
		return -1, st, errors.New("expected a canonical directory with safe ownership and permissions")
	}
	return fd, st, nil
}

func privateChild(parent int, path string, exclusive bool) (int, unix.Stat_t, error) {
	var st unix.Stat_t
	name := filepath.Base(path)
	if err := unix.Mkdirat(parent, name, 0700); err != nil && (err != unix.EEXIST || exclusive) {
		return -1, st, errors.New("cannot create private directory")
	}
	fd, err := unix.Openat(parent, name, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_CLOEXEC|unix.O_NOFOLLOW, 0)
	if err != nil {
		return -1, st, errors.New("cannot open private directory")
	}
	if unix.Fstat(fd, &st) != nil || !canonical(fd, path) || !owned(st) {
		unix.Close(fd)
		return -1, st, errors.New("cannot verify private directory")
	}
	return fd, st, nil
}

func entry(fd int, name string) (unix.Stat_t, error) {
	var st unix.Stat_t
	err := unix.Fstatat(fd, name, &st, unix.AT_SYMLINK_NOFOLLOW)
	return st, err
}

func readFileAt(dir int, name string, limit int64, private bool) ([]byte, unix.Stat_t, error) {
	before, err := entry(dir, name)
	if err != nil {
		return nil, before, err
	}
	if before.Mode&unix.S_IFMT != unix.S_IFREG || before.Nlink != 1 {
		return nil, before, errors.New("expected a regular file without links")
	}
	if private && (!owned(before) || before.Mode&0077 != 0) {
		return nil, before, errors.New("expected a private file owned by you (mode 0600)")
	}
	fd, err := unix.Openat(dir, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, before, changed
	}
	file := os.NewFile(uintptr(fd), name)
	defer file.Close()
	var st unix.Stat_t
	if unix.Fstat(fd, &st) != nil || !unchanged(before, st) {
		return nil, before, changed
	}
	data, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil {
		return nil, before, err
	}
	if int64(len(data)) > limit {
		return nil, before, errors.New("file exceeds the permitted size")
	}
	after, err := entry(dir, name)
	if err != nil || !unchanged(before, after) || int64(len(data)) != before.Size {
		return nil, before, changed
	}
	return data, before, nil
}
