package image

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

var preparationName = regexp.MustCompile(`^prepare-[0-9a-f]{32}$`)

func (s *Store) visitPreparations(visit func(string, string, *preparation, bool) error) error {
	staging := filepath.Join(s.root, "cache/staging")
	_, names, err := cacheDirectory(staging)
	if err != nil {
		return err
	}
	for _, name := range names {
		if !preparationName.MatchString(name) {
			continue
		}
		dir := filepath.Join(staging, name)
		_, files, err := cacheDirectory(dir)
		if err != nil {
			return err
		}
		if !slices.Contains(files, "owner.json") {
			// A crash after sealing or swapping can leave a complete root.
			var root preparedRoot
			if err := readProof(filepath.Join(dir, "manifest.json"), &root); err != nil {
				return errCache
			}
			if err := visit(dir, root.Reference, nil, true); err != nil {
				return err
			}
			continue
		}
		a := &preparation{dir: dir}
		if readProof(filepath.Join(dir, "owner.json"), &a.owner) != nil || a.owner.RunID != strings.TrimPrefix(name, "prepare-") || !validDigest(a.owner.Manifest) || a.owner.Host <= 0 || a.owner.Layers == nil {
			return errCache
		}
		a.disk = storage.Disk{Path: filepath.Join(dir, "rootfs.ext4"), ID: a.owner.Disk, Size: a.owner.Size, ReadOnly: slices.Contains(files, "manifest.json")}
		if err := visit(dir, a.owner.Reference, a, true); err != nil {
			return err
		}
	}
	return nil
}

func (a *preparation) recoverable(lock storage.FileID) (preparedRoot, error) {
	// Pending native starts are visible only to their originating process.
	if a.owner.Lock != lock || a.owner.Host != os.Getpid() && !errors.Is(unix.Kill(a.owner.Host, 0), unix.ESRCH) {
		return preparedRoot{}, errCache
	}
	if err := a.check(a.disk.ReadOnly); err != nil {
		return preparedRoot{}, err
	}
	if !a.disk.ReadOnly {
		return preparedRoot{}, nil
	}
	root, err := verifyManifest(a.dir, a.owner.Reference, lock, a.owner.Directory)
	if err != nil || root.Manifest != a.owner.Manifest || root.Disk != a.disk.ID {
		return preparedRoot{}, errCache
	}
	return root, nil
}

func (a *preparation) discard(ctx context.Context, journal *state.Store) error {
	root, err := a.recoverable(a.owner.Lock)
	if err != nil {
		return err
	}
	if err := journal.RemoveOperations(ctx, a.owner.RunID); err != nil {
		return err
	}
	if !a.disk.ReadOnly {
		return a.discardPartial()
	}
	if err := a.finish(); err != nil {
		return err
	}
	return discardRoot(a.dir, root)
}
