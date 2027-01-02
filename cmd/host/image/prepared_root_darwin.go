package image

import (
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"slices"

	"github.com/opencontainers/go-digest"
	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

var errCache = errors.New("cannot verify prepared cache ownership or integrity; preserve the files for recovery")

type preparedRoot struct {
	Version               int
	Reference             string
	Manifest              digest.Digest
	Lock, Directory, Disk storage.FileID
	Size                  int64
	Hash                  string
}

func (r preparedRoot) disk(dir string) storage.Disk {
	return storage.Disk{Path: filepath.Join(dir, "rootfs.ext4"), ID: r.Disk, Size: r.Size, ReadOnly: true}
}

// The checksum binds the complete record, not just the rootfs bytes. The
// private directory and file identities establish ownership independently.
type cacheProof struct {
	File     storage.FileID
	Data     json.RawMessage
	Checksum digest.Digest
}

func writeProof(path string, value any) error {
	data, err := json.Marshal(value)
	if err != nil {
		return err
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL|unix.O_NOFOLLOW_ANY, 0400)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if err = json.NewEncoder(f).Encode(cacheProof{storage.Identity(info), data, digest.FromBytes(data)}); err == nil {
		err = f.Sync()
	}
	if err != nil {
		if now, statErr := os.Lstat(path); statErr == nil && os.SameFile(info, now) {
			return errors.Join(err, os.Remove(path))
		}
	}
	return err
}

func readProof(path string, value any) error {
	f, err := regular(path)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.Mode() != 0400 || info.Size() > 16<<20 {
		return errCache
	}
	b, err := io.ReadAll(io.LimitReader(f, info.Size()+1))
	if err != nil {
		return err
	}
	var proof cacheProof
	if decodeMetadata(b, &proof, true) != nil || proof.File != storage.Identity(info) || digest.FromBytes(proof.Data) != proof.Checksum || decodeMetadata(proof.Data, value, true) != nil {
		return errCache
	}
	return nil
}

func cacheDirectory(path string) (storage.FileID, []string, error) {
	dir, err := storage.PrivateDirectory(path)
	if err != nil {
		return storage.FileID{}, nil, err
	}
	defer dir.Close()
	info, err := dir.Stat()
	if err != nil {
		return storage.FileID{}, nil, err
	}
	names, err := dir.Readdirnames(-1)
	slices.Sort(names)
	return storage.Identity(info), names, err
}

func sealRoot(d storage.Disk, ref string, manifest digest.Digest, lock storage.FileID) (preparedRoot, error) {
	dir := filepath.Dir(d.Path)
	id, _, err := cacheDirectory(dir)
	if err != nil {
		return preparedRoot{}, err
	}
	f, err := storage.OpenPrivate(d.Path)
	if err != nil {
		return preparedRoot{}, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || storage.Identity(info) != d.ID || info.Size() != d.Size {
		return preparedRoot{}, errCache
	}
	// ext4 superblock: clean unmount, journal present, no pending replay.
	var b [1024]byte
	if _, err := f.ReadAt(b[:], 1024); err != nil {
		return preparedRoot{}, err
	}
	le := binary.LittleEndian
	blocks := uint64(le.Uint32(b[4:])) | uint64(le.Uint32(b[336:]))<<32
	shift := le.Uint32(b[24:])
	if le.Uint16(b[56:]) != 0xef53 || le.Uint16(b[58:]) != 1 || b[92]&4 == 0 || b[96]&4 != 0 || shift > 2 || d.Size%(1024<<shift) != 0 || blocks != uint64(d.Size)/(1024<<shift) {
		return preparedRoot{}, errors.New("expected a complete, cleanly unmounted ext4 root")
	}
	if err := f.Chmod(0400); err != nil {
		return preparedRoot{}, err
	}
	if err := f.Sync(); err != nil {
		return preparedRoot{}, err
	}
	hash, err := storage.SparseHash(d.Path)
	if err != nil {
		return preparedRoot{}, err
	}
	root := preparedRoot{1, ref, manifest, lock, id, d.ID, d.Size, hash}
	if err := root.disk(dir).Check(); err != nil {
		return preparedRoot{}, err
	}
	return root, writeProof(filepath.Join(dir, "manifest.json"), root)
}

// Compare metadata across waits without hashing a large root under the OCI
// lock or a project's revocation fence. Include the directory for extra names.
type rootVersion [3]struct {
	id                storage.FileID
	size              int64
	changed, modified unix.Timespec
}

func rootSnapshot(dir string) (rootVersion, error) {
	var snapshot rootVersion
	for i, name := range []string{".", "rootfs.ext4", "manifest.json"} {
		var st unix.Stat_t
		if err := unix.Lstat(filepath.Join(dir, name), &st); err != nil {
			return rootVersion{}, err
		}
		snapshot[i].id = storage.FileID{Device: st.Dev, Inode: st.Ino}
		snapshot[i].size, snapshot[i].changed, snapshot[i].modified = st.Size, st.Ctim, st.Mtim
	}
	return snapshot, nil
}

func (v rootVersion) check(dir string) error {
	now, err := rootSnapshot(dir)
	if err != nil || v != now {
		return errCache
	}
	return nil
}

func verifyRoot(dir, ref string, lock storage.FileID) (preparedRoot, error) {
	id, names, err := cacheDirectory(dir)
	if err != nil {
		return preparedRoot{}, err
	}
	if !slices.Equal(names, []string{"manifest.json", "rootfs.ext4"}) {
		return preparedRoot{}, errCache
	}
	return verifyManifest(dir, ref, lock, id)
}

func verifyManifest(dir, ref string, lock, id storage.FileID) (preparedRoot, error) {
	var r preparedRoot
	if readProof(filepath.Join(dir, "manifest.json"), &r) != nil || r.Version != 1 || r.Reference != ref || !validDigest(r.Manifest) || r.Lock != lock || r.Directory != id {
		return preparedRoot{}, errCache
	}
	if err := r.verifyDisk(r.disk(dir)); err != nil {
		return preparedRoot{}, err
	}
	return r, nil
}

func (r preparedRoot) verifyDisk(d storage.Disk) error {
	if err := d.Check(); err != nil {
		return err
	}
	hash, err := storage.SparseHash(d.Path)
	if err != nil || hash != r.Hash || d.Size != r.Size {
		return errors.Join(errCache, err)
	}
	return d.Check()
}
