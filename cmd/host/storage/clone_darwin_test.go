package storage_test

import (
	"errors"
	"os"
	"testing"

	"sbx/cmd/host/storage"
)

func TestSparseHash(t *testing.T) {
	path := diskPath(t)
	disk, err := storage.CreateDisk(path, 4*gib, mib)
	check(t, err)
	f, err := os.OpenFile(path, os.O_WRONLY, 0)
	check(t, err)
	defer f.Close()
	hash := func() string {
		t.Helper()
		value, err := storage.SparseHash(path)
		check(t, err)
		return value
	}
	empty := hash()
	zeros := make([]byte, mib)
	_, err = f.WriteAt(zeros, gib)
	check(t, err)
	if empty != hash() {
		t.Fatal("hole and allocated zero data differ")
	}
	_, err = f.WriteAt([]byte{255}, gib)
	check(t, err)
	first := hash()
	_, err = f.WriteAt([]byte{0}, gib)
	check(t, err)
	_, err = f.WriteAt([]byte{255}, 2*gib)
	check(t, err)
	moved := hash()
	if moved == first {
		t.Fatal("hash did not distinguish identical data at different block offsets")
	}
	_, err = f.WriteAt([]byte{254}, 2*gib)
	check(t, err)
	if hash() == moved {
		t.Fatal("hash did not distinguish different data at the same block offset")
	}
	_, err = f.WriteAt([]byte{0}, 2*gib)
	check(t, err)
	_, err = f.WriteAt([]byte{255}, disk.Size-1)
	check(t, err)
	last := hash()
	if first == empty || last == empty || first == last {
		t.Fatal("hash did not bind contents and offset")
	}
	_, err = disk.Grow(5*gib, mib)
	check(t, err)
	if hash() == last {
		t.Fatal("hash omitted length of trailing hole")
	}
}

func TestAPFSClone(t *testing.T) {
	src := diskPath(t)
	dst := src + ".clone"
	data := make([]byte, 512)
	copy(data, "sealed image")
	check(t, os.WriteFile(src, data, 0400))
	check(t, storage.Clone(src, dst, 0400))
	clone, err := storage.InspectDisk(dst)
	check(t, err)
	check(t, clone.Check())
	if !clone.ReadOnly {
		t.Fatal("writable image clone")
	}
	if _, err := clone.Grow(1024, mib); err == nil {
		t.Fatal("read-only clone grew")
	}
	if err := storage.Clone(src, dst, 0600); !errors.Is(err, os.ErrExist) {
		t.Fatal("existing clone not protected", err)
	}
	working := dst + ".working"
	check(t, storage.Clone(src, working, 0600))
	check(t, os.WriteFile(working, []byte("workspace"), 0600))
	check(t, os.Remove(src))
	got, err := os.ReadFile(dst)
	check(t, err)
	if string(got) != string(data) {
		t.Fatal("clone changed after independent modification or prune")
	}
	check(t, os.Symlink(dst, src))
	if err := storage.Clone(src, dst+".unsafe", 0600); err == nil {
		t.Fatal("redirected source accepted")
	}
	if err := storage.Clone(dst, dst+".open", 0666); err == nil {
		t.Fatal("public destination accepted")
	}
}
