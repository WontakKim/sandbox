package image

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"time"

	"github.com/opencontainers/go-digest"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	wire "sbx/proto/guest"
)

func newPreparationID() string {
	var random [16]byte
	rand.Read(random[:])
	return hex.EncodeToString(random[:])
}

func (s *Store) stagePath(run string) string {
	return filepath.Join(s.root, "cache/staging", "prepare-"+run)
}

type preparationOwner struct {
	RunID, Reference                string
	Host                            int
	Manifest                        digest.Digest
	Directory, Lock, Disk, LayerDir storage.FileID
	Size                            int64
	Layers                          map[string]storage.FileID
}

type preparation struct {
	dir     string
	owner   preparationOwner
	disk    storage.Disk
	request *wire.Prepare
	prefix  int
}

func (s *Store) newStage(ctx context.Context, pin *Pin, id storage.FileID, size, required int64) (*preparation, error) {
	run := newPreparationID()
	dir := s.stagePath(run)
	if err := storage.CheckSpace(filepath.Dir(dir), required); err != nil {
		return nil, err
	}
	if err := os.Mkdir(dir, 0700); err != nil {
		return nil, err
	}
	a := &preparation{dir: dir, request: &wire.Prepare{Tag: vm.LayersTag, ManifestDigest: string(pin.Manifest.Digest)}}
	a.owner = preparationOwner{RunID: run, Reference: pin.Reference, Host: os.Getpid(), Manifest: pin.Manifest.Digest, Lock: id, Layers: map[string]storage.FileID{}}
	var err error
	a.owner.Directory, _, err = cacheDirectory(dir)
	if err != nil {
		return nil, err
	}
	a.disk, a.prefix, err = s.seed(ctx, pin, filepath.Join(dir, "rootfs.ext4"), size, required)
	if err != nil {
		if a.disk.ID.Inode != 0 {
			return nil, errors.Join(err, a.discardPartial())
		}
		if now, names, check := cacheDirectory(dir); check != nil || a.owner.Directory != now || len(names) != 0 {
			return nil, errors.Join(err, errCache)
		}
		return nil, errors.Join(err, os.Remove(dir))
	}
	a.owner.Disk, a.owner.Size = a.disk.ID, a.disk.Size
	if err := a.cloneLayers(ctx, pin); err != nil {
		return nil, errors.Join(err, a.discardPartial())
	}
	marker := filepath.Join(dir, "owner.json")
	if err := writeProof(marker, a.owner); err != nil {
		return nil, errors.Join(err, a.discardPartial())
	}
	if err := s.flush(filepath.Join(dir, "layers"), dir, filepath.Dir(dir)); err != nil {
		return nil, errors.Join(err, a.discardPartial())
	}
	return a, nil
}

func (s *Store) seed(ctx context.Context, pin *Pin, path string, size, required int64) (storage.Disk, int, error) {
	// Never wait for another reference while holding the child's lock.
	// Missing, stale, busy or damaged parents are not needed for a full unpack.
	var root preparedRoot
	var n int
	var parent *storage.Lock
	if pin.Parent != "" {
		if lock, err := s.lockCache(pin.Parent); err == nil {
			defer lock.Close()
			parent = lock
			root, n = s.parentPrefix(ctx, pin, lock)
		}
	}
	if err := ctx.Err(); err != nil {
		return storage.Disk{}, 0, err
	}
	if n == 0 {
		d, err := storage.CreateDisk(path, size, required)
		return d, 0, err
	}
	source := root.disk(s.cachePath(pin.Parent))
	if err := storage.Clone(source.Path, path, 0600); err != nil {
		return storage.Disk{}, 0, err
	}
	d, err := storage.InspectDisk(path)
	if err != nil {
		return storage.Disk{}, 0, err
	}
	if err := errors.Join(root.verifyDisk(d), source.Check(), parent.Check(), vm.CheckDetached(d)); err != nil {
		return d, 0, err
	}
	if d.Size >= size {
		return d, n, nil
	}
	grown, err := d.Grow(size, required)
	if err != nil {
		return d, 0, err
	}
	return grown, n, nil
}

func (s *Store) parentPrefix(ctx context.Context, pin *Pin, lock *storage.Lock) (preparedRoot, int) {
	id, err := lock.Identity()
	if err != nil {
		return preparedRoot{}, 0
	}
	root, err := verifyRoot(s.cachePath(pin.Parent), pin.Parent, id)
	if err != nil || root.Manifest != pin.ParentDigest {
		return preparedRoot{}, 0
	}
	parent, err := s.Pin(ctx, pin.Parent)
	if err != nil {
		return preparedRoot{}, 0
	}
	defer parent.Close()
	prefix := parent.Config.RootFS.DiffIDs
	ids := pin.Config.RootFS.DiffIDs
	if parent.Manifest.Digest != root.Manifest || len(ids) < len(prefix) || !slices.Equal(prefix, ids[:len(prefix)]) {
		return preparedRoot{}, 0
	}
	return root, len(prefix)
}

func (a *preparation) cloneLayers(ctx context.Context, pin *Pin) error {
	dir := filepath.Join(a.dir, "layers")
	if err := os.Mkdir(dir, 0700); err != nil {
		return err
	}
	id, _, err := cacheDirectory(dir)
	if err != nil {
		return err
	}
	a.owner.LayerDir = id
	for i := a.prefix; i < len(pin.Layers); i++ {
		layer := pin.Layers[i]
		if err := ctx.Err(); err != nil {
			return err
		}
		a.request.Layers = append(a.request.Layers, &wire.Layer{Digest: string(layer.Digest), MediaType: layer.MediaType, SizeBytes: uint64(layer.Size), DiffId: string(pin.Config.RootFS.DiffIDs[i])})
		name := layer.Digest.Encoded()
		if _, ok := a.owner.Layers[name]; ok {
			continue
		}
		src, err := pin.LayerPath(i)
		if err != nil {
			return err
		}
		path := filepath.Join(dir, name)
		if err := storage.Clone(src, path, 0400); err != nil {
			return err
		}
		f, err := regular(path)
		if err != nil {
			return err
		}
		info, err := f.Stat()
		if err != nil {
			f.Close()
			return err
		}
		a.owner.Layers[name] = storage.Identity(info)
		// Clone opens by name, so verify the private copy before exporting it.
		actual, err := digest.FromReader(scanReader{ctx, f})
		f.Close()
		if err != nil {
			return err
		}
		if actual != layer.Digest {
			return errors.New("cloned layer does not match the selected image")
		}
	}
	return nil
}

func (a *preparation) check(sealed bool) error {
	id, names, err := cacheDirectory(a.dir)
	want := []string{"layers", "owner.json", "rootfs.ext4"}
	if sealed {
		want = append([]string{"manifest.json"}, want...)
		slices.Sort(want)
	}
	if err != nil || id != a.owner.Directory || !slices.Equal(names, want) {
		return errCache
	}
	var owner preparationOwner
	if readProof(filepath.Join(a.dir, "owner.json"), &owner) != nil || !reflect.DeepEqual(owner, a.owner) {
		return errCache
	}
	if err := a.checkLayers(); err != nil {
		return err
	}
	disk := a.disk
	disk.ReadOnly = sealed || disk.ReadOnly
	return vm.CheckDetached(disk)
}

func (a *preparation) checkLayers() error {
	path := filepath.Join(a.dir, "layers")
	id, names, err := cacheDirectory(path)
	if err != nil || id != a.owner.LayerDir || len(names) != len(a.owner.Layers) {
		return errCache
	}
	for _, name := range names {
		if !bareDigest.MatchString(name) {
			return errCache
		}
		f, err := regular(filepath.Join(path, name))
		if err != nil {
			return err
		}
		info, err := f.Stat()
		f.Close()
		if err != nil || info.Mode() != 0400 || storage.Identity(info) != a.owner.Layers[name] {
			return errCache
		}
	}
	return nil
}

func (a *preparation) apply(ctx context.Context, journal *state.Store, run prepareVM) error {
	if err := a.check(false); err != nil {
		return err
	}
	cfg := vm.Config{Mode: wire.Mode_PREPARATION, Kind: wire.Disk_NEW, RunID: a.owner.RunID, Disk: a.disk, Layers: filepath.Join(a.dir, "layers")}
	if a.prefix > 0 {
		cfg.Kind = wire.Disk_PARENT
	}
	err := run(ctx, cfg, a.request)
	if errors.Is(err, errStop) {
		return err
	}
	if check := a.check(false); check != nil {
		return errors.Join(err, check)
	}
	cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if release := journal.RemoveOperations(cleanup, cfg.RunID); release != nil {
		return errors.Join(err, release)
	}
	if err = errors.Join(ctx.Err(), err); err != nil {
		return errors.Join(err, a.discardPartial())
	}
	return nil
}

func (a *preparation) finish() error {
	if err := a.check(true); err != nil {
		return err
	}
	return a.removeInputs()
}

func (a *preparation) removeInputs() error {
	if err := a.checkLayers(); err != nil {
		return err
	}
	path := filepath.Join(a.dir, "layers")
	for name := range a.owner.Layers {
		if err := os.Remove(filepath.Join(path, name)); err != nil {
			return err
		}
	}
	if err := os.Remove(path); err != nil {
		return err
	}
	marker := filepath.Join(a.dir, "owner.json")
	if _, err := os.Lstat(marker); errors.Is(err, os.ErrNotExist) {
		return nil
	}
	var owner preparationOwner
	if readProof(marker, &owner) != nil || !reflect.DeepEqual(owner, a.owner) {
		return errCache
	}
	return os.Remove(marker)
}

func (a *preparation) discardPartial() error {
	id, names, err := cacheDirectory(a.dir)
	if err != nil || id != a.owner.Directory {
		return errCache
	}
	if slices.Contains(names, "owner.json") {
		if err := a.check(false); err != nil {
			return err
		}
	} else if !slices.Equal(names, []string{"layers", "rootfs.ext4"}) && !slices.Equal(names, []string{"rootfs.ext4"}) {
		return errCache
	}
	if err := vm.CheckDetached(a.disk); err != nil {
		return err
	}
	if slices.Contains(names, "layers") {
		if err := a.removeInputs(); err != nil {
			return err
		}
	}
	if err := os.Remove(a.disk.Path); err != nil {
		return err
	}
	return os.Remove(a.dir)
}
