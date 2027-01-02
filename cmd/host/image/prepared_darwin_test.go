package image

import (
	"encoding/binary"
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/storage"
)

// Model the fields attested by a successful Guest unmount, not a mountable
// filesystem. The signed VM tests use the actual e2fsprogs and Guest.
func cleanHeader(t *testing.T, disk storage.Disk) {
	t.Helper()
	f, err := os.OpenFile(disk.Path, os.O_WRONLY, 0)
	check(t, err)
	b := make([]byte, 1024)
	binary.LittleEndian.PutUint32(b[4:], uint32(disk.Size/4096))
	b[24] = 2
	b[56], b[57], b[58], b[92] = 0x53, 0xef, 1, 4
	_, err = f.WriteAt(b, 1024)
	check(t, err)
	check(t, f.Close())
}

func TestPreparedRoot(t *testing.T) {
	const ref = "global/dev"
	image := sum([]byte("manifest"))
	lock := storage.FileID{Device: 1, Inode: 3}
	fresh := func(t *testing.T) storage.Disk {
		disk, err := storage.CreateDisk(temp(t)+"/rootfs.ext4", 1<<20, 4096)
		check(t, err)
		cleanHeader(t, disk)
		return disk
	}
	for field, offset := range map[string]int64{"magic": 56, "dirty": 58, "journal": 92, "replay": 96, "truncated": 4} {
		t.Run(field, func(t *testing.T) {
			disk := fresh(t)
			f, err := os.OpenFile(disk.Path, os.O_WRONLY, 0)
			check(t, err)
			value := byte(0)
			if offset == 96 || offset == 4 {
				value = 4
			}
			_, err = f.WriteAt([]byte{value}, 1024+offset)
			check(t, err)
			check(t, f.Close())
			if _, err := sealRoot(disk, ref, image, lock); err == nil {
				t.Error("sealed an incomplete filesystem")
			}
		})
	}
	for _, change := range []string{"bytes", "writable", "disk alias", "extra", "manifest", "symlink", "reference", "lock"} {
		t.Run(change, func(t *testing.T) {
			disk := fresh(t)
			sealed, err := sealRoot(disk, ref, image, lock)
			check(t, err)
			dir := filepath.Dir(disk.Path)
			got, err := verifyRoot(dir, ref, lock)
			check(t, err)
			if sealed != got || got.Manifest != image || stat(t, disk.Path).Mode() != 0400 {
				t.Fatal("seal changed after publication")
			}
			name, id := ref, lock
			manifest := dir + "/manifest.json"
			switch change {
			case "bytes":
				check(t, os.Chmod(disk.Path, 0600))
				f, err := os.OpenFile(disk.Path, os.O_WRONLY, 0)
				check(t, err)
				_, err = f.WriteAt([]byte("damage"), 8192)
				check(t, err)
				check(t, f.Close())
				check(t, os.Chmod(disk.Path, 0400))
			case "writable":
				check(t, os.Chmod(disk.Path, 0600))
			case "disk alias":
				check(t, os.Link(disk.Path, temp(t)+"/alias"))
			case "extra":
				write(t, dir+"/other", "keep")
			case "manifest":
				b := load(t, manifest)
				check(t, os.Rename(manifest, temp(t)+"/old"))
				check(t, os.WriteFile(manifest, b, 0400))
			case "symlink":
				other := temp(t) + "/original"
				check(t, os.Rename(dir, other))
				check(t, os.Symlink(other, dir))
			case "reference":
				name = "global/other"
			case "lock":
				id.Inode++
			}
			if _, err := verifyRoot(dir, name, id); err == nil {
				t.Error("accepted changed cache")
			}
		})
	}
}
