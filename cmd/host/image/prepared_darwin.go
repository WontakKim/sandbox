package image

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"reflect"
	"strings"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	wire "sbx/proto/guest"
)

// Prepared holds the reference lock through cloning. Close it before waiting
// for another preparation or interactive confirmation.
type Prepared struct {
	Reused bool
	store  *Store
	lock   *storage.Lock
	dir    string
	root   preparedRoot
}

func (p *Prepared) Close() error { return p.lock.Close() }

func (s *Store) cachePath(ref string) string { return filepath.Join(s.root, "cache/prepared", ref) }
func (s *Store) cacheLock(ref string) string {
	return filepath.Join(s.root, "state/locks", "prepare-"+strings.ReplaceAll(ref, "/", "-")+".lock")
}

// Only initial preparation may create a reference lock.
func (s *Store) lockCache(ref string) (*storage.Lock, error) {
	path := s.cacheLock(ref)
	if _, err := os.Lstat(path); err != nil {
		return nil, errCache
	}
	return storage.TryLock(path)
}

func (s *Store) cachePaths() error {
	for _, part := range []string{"cache", "cache/prepared", "cache/staging", "state", "state/locks"} {
		d, err := storage.PrivateDirectory(filepath.Join(s.root, part))
		if err != nil {
			return err
		}
		d.Close()
	}
	return nil
}

// Pin fields are also consumed by callers. Check them against the actual
// selection and the open files before using any of them to provision a VM.
func (s *Store) checkPin(pin *Pin) error {
	lock, err := s.lock(unix.LOCK_SH)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := s.index()
	if err != nil {
		return err
	}
	current := lookup(idx, pin.Reference)
	if current.Digest == "" || !reflect.DeepEqual(current, pin.Manifest) {
		return errors.New("selected image changed; select it again")
	}
	actual, err := s.pinLocked(current)
	if err != nil {
		return err
	}
	defer actual.Close()
	if !reflect.DeepEqual(actual.Packed, pin.Packed) || len(pin.files) != len(actual.files) {
		return errors.New("image pin changed or closed")
	}
	for i, f := range actual.files {
		a, err := f.Stat()
		if err != nil {
			return err
		}
		b, err := pin.files[i].Stat()
		if err != nil || !os.SameFile(a, b) {
			return errors.New("pinned image file replaced")
		}
	}
	return nil
}

type prepareVM func(context.Context, vm.Config, *wire.Prepare) error

func (s *Store) prepare(ctx context.Context, pin *Pin, journal *state.Store, fence func() (func(), error), run prepareVM) (*Prepared, error) {
	if pin == nil || journal == nil || !validReference(pin.Reference) {
		return nil, errors.New("an open image pin and operation journal are required")
	}
	if err := s.checkPin(pin); err != nil {
		return nil, err
	}
	if err := s.cachePaths(); err != nil {
		return nil, err
	}
	p := &Prepared{store: s, dir: s.cachePath(pin.Reference)}
	path := s.cacheLock(pin.Reference)
	if _, err := os.Lstat(p.dir); err == nil {
		if _, err := os.Lstat(path); err != nil {
			return nil, errCache
		}
	}
	lock, err := storage.Acquire(ctx, path)
	if err != nil {
		return nil, err
	}
	p.lock = lock
	if err := p.ensure(ctx, pin, journal, fence, run); err != nil {
		p.Close()
		return nil, err
	}
	p.recordUse()
	return p, nil
}

func (p *Prepared) ensure(ctx context.Context, pin *Pin, journal *state.Store, fence func() (func(), error), run prepareVM) error {
	id, err := p.lock.Identity()
	if err != nil {
		return err
	}
	scope := filepath.Dir(p.dir)
	if err := os.Mkdir(scope, 0700); err != nil && !errors.Is(err, os.ErrExist) {
		return err
	}
	scopeID, _, err := cacheDirectory(scope)
	if err != nil {
		return err
	}
	if _, err := os.Lstat(p.dir); err == nil {
		p.root, err = verifyRoot(p.dir, pin.Reference, id)
		if err != nil {
			return err
		}
		if p.root.Manifest == pin.Manifest.Digest {
			p.Reused = true
			return p.store.checkPin(pin)
		}
		if err := vm.CheckDetached(p.root.disk(p.dir)); err != nil {
			return err
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := p.store.checkPin(pin); err != nil {
		return err
	}
	size, required, err := pin.PreparationSize(ctx)
	if err != nil {
		return err
	}
	stage, err := p.store.newStage(ctx, pin, id, size, required)
	if err != nil {
		return err
	}
	if err := stage.apply(ctx, journal, run); err != nil {
		// A failed Apply may have partially unpacked a layer. Retry once
		// from a pristine seed, never on the contents of the failed disk.
		capacity := stage.disk.Size
		if !onlyNoSpace(err) || ctx.Err() != nil || capacity > math.MaxInt64/2 {
			return err
		}
		stage, err = p.store.newStage(ctx, pin, id, capacity*2, required+capacity)
		if err != nil {
			return err
		}
		if err := stage.apply(ctx, journal, run); err != nil {
			return err
		}
	}
	old := p.root
	p.root, err = sealRoot(stage.disk, pin.Reference, pin.Manifest.Digest, id)
	if err != nil {
		if info, statErr := os.Lstat(stage.disk.Path); statErr == nil {
			stage.disk.ReadOnly = info.Mode() == 0400
		}
		return errors.Join(err, stage.discardPartial())
	}
	if err := stage.finish(); err != nil {
		return err
	}
	if err := p.store.flush(stage.dir); err != nil {
		return err
	}
	if err := p.publish(ctx, stage.dir, pin, scopeID, old, fence); err != nil {
		return errors.Join(err, discardRoot(stage.dir, p.root))
	}
	if err := p.store.flush(scope, filepath.Dir(stage.dir)); err != nil {
		return err
	}
	if old.Manifest != "" {
		return discardRoot(stage.dir, old)
	}
	return nil
}

// The journal joins the Guest outcome with persistence and ACK errors.
func onlyNoSpace(err error) bool {
	for {
		joined, ok := err.(interface{ Unwrap() []error })
		if !ok || len(joined.Unwrap()) != 1 {
			return err == guest.ErrNoSpace
		}
		err = joined.Unwrap()[0]
	}
}

func (p *Prepared) publish(ctx context.Context, dir string, pin *Pin, scopeID storage.FileID, old preparedRoot, fence func() (func(), error)) error {
	ready, err := rootSnapshot(dir)
	if err != nil {
		return err
	}
	root, err := verifyRoot(dir, pin.Reference, p.root.Lock)
	if err != nil || root != p.root {
		return errors.Join(errCache, err)
	}
	var previous rootVersion
	flags := uint32(unix.RENAME_EXCL)
	if old.Manifest != "" {
		previous, err = rootSnapshot(p.dir)
		if err != nil {
			return err
		}
		current, err := verifyRoot(p.dir, pin.Reference, p.root.Lock)
		if err != nil || current != old {
			return errCache
		}
		flags = unix.RENAME_SWAP
	}
	if fence != nil {
		release, err := fence()
		if err != nil {
			return err
		}
		if release == nil {
			return errors.New("missing publication fence release")
		}
		defer release()
	}
	lock, err := p.store.lock(unix.LOCK_SH)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := p.store.index()
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(lookup(idx, pin.Reference), pin.Manifest) {
		return errors.New("image changed during preparation; select it again")
	}
	id, _, err := cacheDirectory(filepath.Dir(p.dir))
	if err != nil || id != scopeID {
		return errCache
	}
	if err := p.lock.Check(); err != nil {
		return err
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if old.Manifest != "" {
		if err := errors.Join(vm.CheckDetached(old.disk(p.dir)), previous.check(p.dir)); err != nil {
			return err
		}
	}
	if err := errors.Join(vm.CheckDetached(root.disk(dir)), ready.check(dir)); err != nil {
		return err
	}
	if err := unix.RenamexNp(dir, p.dir, flags); err != nil {
		return fmt.Errorf("publish prepared root: %w", err)
	}
	return nil
}

func discardRoot(dir string, root preparedRoot) error {
	actual, err := verifyRoot(dir, root.Reference, root.Lock)
	if err != nil || actual != root {
		return errors.Join(errCache, err)
	}
	d := root.disk(dir)
	if err := vm.CheckDetached(d); err != nil {
		return err
	}
	for _, path := range []string{d.Path, filepath.Join(dir, "manifest.json"), dir} {
		if err := os.Remove(path); err != nil {
			return err
		}
	}
	return nil
}
