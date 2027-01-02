// Package state serializes Host ownership, admission and operation results.
package state

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"unicode/utf8"
	"unsafe"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

type Store struct {
	root string
	dirs map[string]storage.FileID
}

func Open(home string) (*Store, error) {
	root, err := storage.Init(home)
	if err != nil {
		return nil, err
	}
	f, err := os.OpenFile(root, unix.O_DIRECTORY|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	root, err = physicalPath(f)
	if err != nil {
		return nil, err
	}
	s := &Store{root: root, dirs: make(map[string]storage.FileID)}
	for _, dir := range []string{"state", "state/operations", "state/locks", "state/workspaces", "runtime"} {
		path := filepath.Join(root, dir)
		s.dirs[path], err = directoryID(path)
		if err != nil {
			return nil, err
		}
	}
	return s, nil
}

func (s *Store) checkDirectories() error {
	for path, id := range s.dirs {
		if current, err := directoryID(path); err != nil || current != id {
			return fmt.Errorf("%w: cannot verify private directory %s", ErrRecovery, path)
		}
	}
	return nil
}

func (s *Store) guard(ctx context.Context, name string) (*storage.Lock, error) {
	lock, err := storage.Acquire(ctx, s.lockPath(name))
	if err != nil {
		return nil, err
	}
	if err := s.checkDirectories(); err != nil {
		lock.Close()
		return nil, err
	}
	return lock, nil
}

type Workspace struct {
	ID        string
	Path      string
	Directory storage.FileID
}

func workspaceID(path string, id storage.FileID) string {
	return fmt.Sprintf("%x", sha256.Sum256(fmt.Appendf(nil, "%s\x00%d:%d", path, id.Device, id.Inode)))
}

// EvalSymlinks alone preserves alternate spelling on case-insensitive APFS.
func physicalPath(f *os.File) (string, error) {
	var buf [unix.PathMax]byte
	_, _, errno := unix.Syscall(unix.SYS_FCNTL, f.Fd(), unix.F_GETPATH, uintptr(unsafe.Pointer(&buf[0])))
	if errno != 0 {
		return "", errno
	}
	path := unix.ByteSliceToString(buf[:])
	if !utf8.ValidString(path) || !strings.HasPrefix(path, "/") {
		return "", errors.New("expected an absolute UTF-8 path")
	}
	return path, nil
}

func overlaps(a, b string) bool {
	return a == "/" || b == "/" || strings.HasPrefix(a+"/", b+"/") || strings.HasPrefix(b+"/", a+"/")
}

func (s *Store) Resolve(path string) (Workspace, error) {
	f, err := os.OpenFile(path, unix.O_DIRECTORY, 0)
	if err != nil {
		return Workspace{}, err
	}
	defer f.Close()
	physical, err := physicalPath(f)
	if err != nil {
		return Workspace{}, err
	}
	if overlaps(physical, s.root) {
		return Workspace{}, errors.New("choose a project that does not overlap ~/.sbx")
	}
	if err := unix.Access(physical, unix.X_OK); err != nil {
		return Workspace{}, err
	}
	info, err := f.Stat()
	if err != nil {
		return Workspace{}, err
	}
	id := storage.Identity(info)
	return Workspace{ID: workspaceID(physical, id), Path: physical, Directory: id}, nil
}
