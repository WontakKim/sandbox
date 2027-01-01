package storage

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

var ErrBusy = errors.New("lock held by another operation")

type Lock struct{ file *os.File }

func (l *Lock) Close() error { return l.file.Close() }

func (l *Lock) Check() error { return checkFile(l.file, 0600) }

func (l *Lock) Identity() (FileID, error) {
	if err := l.Check(); err != nil {
		return FileID{}, err
	}
	info, err := l.file.Stat()
	if err != nil {
		return FileID{}, err
	}
	return Identity(info), nil
}

func checkFile(f *os.File, mode os.FileMode) error {
	info, err := f.Stat()
	if err != nil {
		return err
	}
	stat := info.Sys().(*syscall.Stat_t)
	if !info.Mode().IsRegular() || info.Mode() != mode || stat.Uid != uint32(os.Geteuid()) || stat.Nlink != 1 {
		return fmt.Errorf("expected a single private regular file with mode %04o: %s", mode, f.Name())
	}
	current, err := os.Lstat(f.Name())
	if err != nil {
		return err
	}
	if !os.SameFile(info, current) {
		return fmt.Errorf("file replaced: %s", f.Name())
	}
	return nil
}

// TryLock uses a permanent lock file. Unlinking it would split competing owners
// between the old inode and its replacement.
func TryLock(path string) (*Lock, error) {
	parent, err := openDirectory(filepath.Dir(path), true)
	if err != nil {
		return nil, err
	}
	defer parent.Close()
	const flags = os.O_RDWR | unix.O_NONBLOCK | unix.O_NOFOLLOW_ANY
	f, err := os.OpenFile(path, flags|os.O_CREATE|os.O_EXCL, 0600)
	if errors.Is(err, os.ErrExist) {
		f, err = os.OpenFile(path, flags, 0)
	} else if err == nil {
		if err = parent.Sync(); err != nil {
			f.Close()
			return nil, err
		}
	}
	if err != nil {
		return nil, err
	}
	l := &Lock{file: f}
	if err = l.Check(); err == nil {
		err = unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB)
		if errors.Is(err, unix.EWOULDBLOCK) {
			err = ErrBusy
		}
	}
	if err == nil {
		err = l.Check()
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return l, nil
}

func Acquire(ctx context.Context, path string) (*Lock, error) {
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		lock, err := TryLock(path)
		if !errors.Is(err, ErrBusy) {
			return lock, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(10 * time.Millisecond):
		}
	}
}
