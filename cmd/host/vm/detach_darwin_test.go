package vm_test

import (
	"context"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func workingDisk(t *testing.T) storage.Disk {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	check(t, os.Chmod(dir, 0700))
	disk, err := storage.CreateDisk(filepath.Join(dir, "disk.ext4"), 4<<20, 4096)
	check(t, err)
	return disk
}

func TestForeignOpenWithoutLock(t *testing.T) {
	disk := workingDisk(t)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	holder := exec.CommandContext(ctx, "/bin/sh", "-ec", `exec 3<>"$1"; printf '!'; read line`, "holder", disk.Path)
	out, err := holder.StdoutPipe()
	check(t, err)
	input, err := holder.StdinPipe()
	check(t, err)
	check(t, holder.Start())
	defer input.Close()
	_, err = io.ReadFull(out, make([]byte, 1))
	check(t, err)
	if vm.CheckDetached(disk) == nil {
		t.Error("accepted a foreign open disk without an advisory lock")
	}
	_, err = io.WriteString(input, "release\n")
	check(t, err)
	check(t, holder.Wait())
	check(t, vm.CheckDetached(disk))
}

func TestDetachedDisk(t *testing.T) {
	disk := workingDisk(t)
	check(t, vm.CheckDetached(disk))
	check(t, os.Rename(disk.Path, disk.Path+".original"))
	replacement, err := storage.CreateDisk(disk.Path, disk.Size, 4096)
	check(t, err)
	if err := vm.CheckDetached(disk); err == nil {
		t.Fatal("accepted a replacement disk")
	}
	check(t, replacement.Check())
}
