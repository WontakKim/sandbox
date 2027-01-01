package storage_test

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"sbx/cmd/host/storage"
)

func TestExclusiveLock(t *testing.T) {
	root, err := storage.Init(t.TempDir())
	check(t, err)
	path := filepath.Join(root, "state/locks/builder")
	first, err := storage.TryLock(path)
	check(t, err)
	if _, err := storage.TryLock(path); !errors.Is(err, storage.ErrBusy) {
		t.Fatalf("second lock: %v", err)
	}
	peer, err := storage.TryLock(path + ".peer")
	check(t, err)
	defer peer.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Millisecond)
	defer cancel()
	if _, err := storage.Acquire(ctx, path); !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	check(t, first.Close())
	next, err := storage.Acquire(t.Context(), path)
	check(t, err)
	defer next.Close()
	check(t, next.Check())
	check(t, os.Rename(path, path+".old"))
	check(t, os.WriteFile(path, nil, 0600))
	if next.Check() == nil {
		t.Fatal("lock replacement went unnoticed")
	}
	check(t, os.Remove(path))
	for _, link := range []func(string, string) error{os.Link, os.Symlink} {
		check(t, link(path+".old", path))
		if _, err := storage.TryLock(path); err == nil || errors.Is(err, storage.ErrBusy) {
			t.Fatal("followed link", err)
		}
		check(t, os.Remove(path))
	}
	check(t, os.WriteFile(path, nil, 0600))
	check(t, os.Chmod(path, 0644))
	if _, err := storage.TryLock(path); err == nil {
		t.Fatal("accepted exposed lock")
	}
}
