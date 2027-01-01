package storage_test

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"syscall"
	"testing"

	"sbx/cmd/host/storage"
)

const (
	mib = 1 << 20
	gib = 1 << 30
)

func TestCapacity(t *testing.T) {
	for memory, want := range map[int64]int64{2: 4, 4: 4, 8: 8, 16: 16, 32: 16} {
		if got := storage.RuntimeSize(memory * gib); got != want*gib {
			t.Errorf("memory %d GiB: got %d bytes", memory, got)
		}
	}
	for data, reserve := range map[int64]int64{mib: 64 * mib, 10 * gib: 512 * mib} {
		size, err := storage.PreparedSize(data, 7*mib, 20*mib, 32*mib)
		check(t, err)
		if size != data+59*mib+reserve {
			t.Errorf("size with inode, metadata, journal and reserve: %d bytes", size)
		}
	}
	for _, bad := range []int64{-1, math.MaxInt64} {
		if _, err := storage.PreparedSize(gib, bad, mib, mib); err == nil {
			t.Fatal("invalid overhead accepted", bad)
		}
	}
}

func diskPath(t *testing.T) string {
	t.Helper()
	root, err := storage.Init(t.TempDir())
	check(t, err)
	return filepath.Join(root, "cache/staging/disk.ext4")
}

func TestSparseDisk(t *testing.T) {
	path := diskPath(t)
	if _, err := storage.CreateDisk(path, 4*gib, math.MaxInt64); !errors.Is(err, syscall.ENOSPC) {
		t.Fatal("expected physical space check", err)
	}
	disk, err := storage.CreateDisk(path, 4*gib, mib)
	check(t, err)
	info, err := os.Stat(path)
	check(t, err)
	stat := info.Sys().(*syscall.Stat_t)
	if info.Size() != 4*gib || stat.Blocks*512 >= info.Size() || info.Mode() != 0600 || disk.ID.Inode != stat.Ino || disk.ID.Device != stat.Dev {
		t.Fatalf("not a fresh private sparse disk: %v, %+v", info, disk)
	}
	f, err := os.OpenFile(path, os.O_WRONLY, 0)
	check(t, err)
	_, err = f.WriteAt([]byte("data"), gib)
	check(t, err)
	check(t, f.Close())
	if _, err := storage.CreateDisk(path, gib, mib); !errors.Is(err, os.ErrExist) {
		t.Fatal("existing disk not protected", err)
	}
	if _, err := disk.Grow(gib, mib); err == nil {
		t.Fatal("shrink permitted")
	}
	next, err := disk.Grow(5*gib, mib)
	check(t, err)
	check(t, next.Check())
	if next.Size != 5*gib || next.ID != disk.ID || disk.Check() == nil {
		t.Fatal("incorrect identity after offline growth", next)
	}
	f, err = os.Open(path)
	check(t, err)
	defer f.Close()
	buf := make([]byte, 4)
	_, err = f.ReadAt(buf, gib)
	check(t, err)
	if string(buf) != "data" {
		t.Fatal("existing bytes lost")
	}
	check(t, os.Link(path, path+".link"))
	if next.Check() == nil {
		t.Fatal("hard link accepted")
	}
	check(t, os.Remove(path+".link"))
	check(t, os.Chmod(path, 0644))
	if next.Check() == nil {
		t.Fatal("unsafe mode accepted")
	}
	check(t, os.Rename(path, path+".saved"))
	_, err = storage.CreateDisk(path, next.Size, mib)
	check(t, err)
	if _, err := next.Grow(6*gib, mib); err == nil {
		t.Fatal("grew a replacement")
	}
}
