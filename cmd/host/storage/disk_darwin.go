package storage

import (
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"syscall"

	"golang.org/x/sys/unix"
)

func RuntimeSize(memory int64) int64 {
	return min(max(memory, 4<<30), 16<<30)
}

// PreparedSize takes byte counts, including the overhead of the chosen ext4 layout.
func PreparedSize(data, inodes, metadata, journal int64) (int64, error) {
	reserve := max(64<<20, data/20)
	size := reserve
	for _, amount := range []int64{data, inodes, metadata, journal} {
		if amount < 0 || amount > math.MaxInt64-size {
			return 0, errors.New("invalid prepared disk size")
		}
		size += amount
	}
	return size, nil
}

// CheckSpace checks actual available bytes, not the logical size of a sparse file.
func CheckSpace(path string, required int64) error {
	if required <= 0 {
		return errors.New("expected a positive physical space requirement")
	}
	var fs unix.Statfs_t
	if err := unix.Statfs(path, &fs); err != nil {
		return err
	}
	if fs.Bavail*uint64(fs.Bsize) < uint64(required) {
		return fmt.Errorf("need %d available bytes: %w", required, unix.ENOSPC)
	}
	return nil
}

type FileID struct {
	Device int32
	Inode  uint64
}

func Identity(info os.FileInfo) FileID {
	stat := info.Sys().(*syscall.Stat_t)
	return FileID{Device: stat.Dev, Inode: stat.Ino}
}

type Disk struct {
	Path     string
	ID       FileID
	Size     int64
	ReadOnly bool
}

func InspectDisk(path string) (Disk, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return Disk{}, err
	}
	if info.Size() <= 0 || info.Size()%512 != 0 {
		return Disk{}, errors.New("invalid disk size")
	}
	d := Disk{Path: path, ID: Identity(info), Size: info.Size(), ReadOnly: info.Mode() == 0400}
	return d, d.Check()
}

func CreateDisk(path string, size, required int64) (Disk, error) {
	if size <= 0 || size%512 != 0 {
		return Disk{}, errors.New("expected a positive whole number of sectors")
	}
	dir, err := openDirectory(filepath.Dir(path), true)
	if err != nil {
		return Disk{}, err
	}
	defer dir.Close()
	if err := CheckSpace(dir.Name(), required); err != nil {
		return Disk{}, err
	}
	f, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_EXCL|unix.O_NOFOLLOW_ANY, 0600)
	if err != nil {
		return Disk{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return Disk{}, err
	}
	disk, err := (Disk{Path: path, ID: Identity(info)}).resize(f, size)
	if err != nil {
		return Disk{}, err
	}
	return disk, dir.Sync()
}

func (d Disk) verify(f *os.File) error {
	mode := os.FileMode(0600)
	if d.ReadOnly {
		mode = 0400
	}
	if err := checkFile(f, mode); err != nil {
		return err
	}
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if Identity(info) != d.ID || info.Size() != d.Size {
		return errors.New("private disk identity or size changed")
	}
	return nil
}

func (d Disk) Check() error {
	f, err := os.OpenFile(d.Path, unix.O_NONBLOCK|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	return d.verify(f)
}

// Grow requires exclusive ownership and confirmed VM detachment. The Guest
// resizes the filesystem separately on the next attachment.
func (d Disk) Grow(size, required int64) (Disk, error) {
	if d.ReadOnly {
		return Disk{}, errors.New("cannot grow a read-only disk")
	}
	if size <= d.Size || size%512 != 0 {
		return Disk{}, errors.New("new capacity must be larger and sector aligned")
	}
	f, err := os.OpenFile(d.Path, os.O_RDWR|unix.O_NONBLOCK|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return Disk{}, err
	}
	defer f.Close()
	if err := CheckSpace(d.Path, required); err != nil {
		return Disk{}, err
	}
	return d.resize(f, size)
}

func (d Disk) resize(f *os.File, size int64) (Disk, error) {
	if err := d.verify(f); err != nil {
		return Disk{}, err
	}
	if err := f.Truncate(size); err != nil {
		return Disk{}, err
	}
	if err := f.Sync(); err != nil {
		return Disk{}, err
	}
	d.Size = size
	return d, d.verify(f)
}
