package storage

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"

	"golang.org/x/sys/unix"
)

// Clone uses a pinned source descriptor and never falls back to copying bytes.
// Callers hold the source's publication lock until this returns.
func Clone(src, dst string, mode os.FileMode) error {
	if mode != 0400 && mode != 0600 {
		return errors.New("expected a private clone mode")
	}
	f, err := os.OpenFile(src, unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if info.Mode()&^0644 != 0 {
		return errors.New("unsafe clone source permissions")
	}
	if err := checkFile(f, info.Mode()); err != nil {
		return err
	}
	dir, err := openDirectory(filepath.Dir(dst), true)
	if err != nil {
		return err
	}
	defer dir.Close()
	if err := CheckSpace(dir.Name(), 1); err != nil {
		return err
	}
	if err := unix.Fclonefileat(int(f.Fd()), int(dir.Fd()), filepath.Base(dst), unix.CLONE_NOOWNERCOPY); err != nil {
		return err
	}
	clone, err := os.OpenFile(dst, unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer clone.Close()
	if err := clone.Chmod(mode); err != nil {
		return err
	}
	if err := checkFile(clone, mode); err != nil {
		return err
	}
	if err := clone.Sync(); err != nil {
		return err
	}
	return dir.Sync()
}

// SparseHash fingerprints an offline disk, not an OCI blob. SHA-256 covers its
// length followed by (offset, bytes) for every nonzero 64 KiB block. Allocation
// differences, including zero-filled extents, do not affect the result.
func SparseHash(path string) (string, error) {
	disk, err := InspectDisk(path)
	if err != nil {
		return "", err
	}
	f, err := os.OpenFile(path, unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return "", err
	}
	defer f.Close()
	if err := disk.verify(f); err != nil {
		return "", err
	}
	const block = 64 << 10
	buf, zero := make([]byte, block), make([]byte, block)
	h := sha256.New()
	h.Write(binary.BigEndian.AppendUint64(nil, uint64(disk.Size)))
	fd := int(f.Fd())
	for pos := int64(0); pos < disk.Size; {
		data, err := unix.Seek(fd, pos, unix.SEEK_DATA)
		if errors.Is(err, unix.ENXIO) {
			break
		}
		if err != nil {
			return "", err
		}
		hole, err := unix.Seek(fd, data, unix.SEEK_HOLE)
		if err != nil {
			return "", err
		}
		if data < pos || data >= hole || hole > disk.Size {
			return "", errors.New("inconsistent sparse disk extents")
		}
		for pos = data / block * block; pos < hole; {
			n := min(disk.Size-pos, block)
			if _, err := f.ReadAt(buf[:n], pos); err != nil {
				return "", err
			}
			if !bytes.Equal(buf[:n], zero[:n]) {
				h.Write(binary.BigEndian.AppendUint64(nil, uint64(pos)))
				h.Write(buf[:n])
			}
			pos += n
		}
	}
	return hex.EncodeToString(h.Sum(nil)), disk.verify(f)
}
