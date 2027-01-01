package bootstrap

import (
	"errors"

	"sbx/proto/guest"
)

const diskPath = "/dev/vdb"

type Device struct {
	Serial                 string
	Size                   uint64
	ReadOnly, InUse, Blank bool
}

func Initialize(mode guest.Mode, disk *guest.Disk, device Device, run func(string, ...string) error) error {
	if !ValidID(disk.GetId()) || len(disk.Id) > 20 || disk.Id != device.Serial || device.Size == 0 ||
		device.Size != disk.SizeBytes || device.InUse || device.ReadOnly {
		return errors.New("working disk identity, size or access mismatch")
	}
	switch disk.Kind {
	case guest.Disk_NEW:
		if !device.Blank {
			return errors.New("refusing to format a nonempty disk")
		}
		// A dense inode table also accommodates images with many small files.
		return run("/sbin/mkfs.ext4", "-q", "-m", "0", "-i", "4096", "-E", "nodiscard", diskPath)
	case guest.Disk_PARENT:
		if mode != guest.Mode_PREPARATION || device.Blank {
			return errors.New("only preparation may grow a cloned filesystem")
		}
		if err := run("/sbin/e2fsck", "-fn", diskPath); err != nil {
			return err
		}
		return run("/sbin/resize2fs", diskPath)
	default:
		return errors.New("invalid working disk kind")
	}
}
