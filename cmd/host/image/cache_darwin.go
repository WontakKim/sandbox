package image

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"time"

	"github.com/opencontainers/go-digest"
	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
)

// LogicalBytes is capacity. AllocatedBytes can include shared extents; neither
// it nor the optional exclusive estimate predicts space freed by deletion.
type CacheEntry struct {
	Reference                    string
	Manifest                     digest.Digest
	Current, Incomplete          bool
	LogicalBytes, AllocatedBytes int64
	ExclusiveBytes               *int64
	LastUsed                     time.Time
}

type cacheTarget struct {
	entry   CacheEntry
	dir     string
	disk    storage.Disk
	root    preparedRoot
	stage   *preparation
	version rootVersion
	indexed digest.Digest
}

type cacheQuery struct {
	only       string
	prune, all bool
	journal    *state.Store
}

func (s *Store) ListCache(ctx context.Context) ([]CacheEntry, error) {
	entries, err := s.reviewCache(ctx, cacheQuery{all: true}, nil)
	return cacheRows(entries), err
}

func cacheRows(targets []cacheTarget) []CacheEntry {
	rows := make([]CacheEntry, len(targets))
	for i, t := range targets {
		rows[i] = t.entry
	}
	return rows
}

// RemoveCache targets a canonical image reference, not a path or display name.
func (s *Store) RemoveCache(ctx context.Context, ref string, confirm func([]CacheEntry) error) error {
	if !validReference(ref) {
		return errors.New("invalid image reference")
	}
	return s.removeCache(ctx, cacheQuery{only: ref, all: true}, confirm)
}

// Prune includes verified, abandoned preparations. Without all, keep every
// sealed root still selected by the packed index, including active images.
func (s *Store) Prune(ctx context.Context, journal *state.Store, all bool, confirm func([]CacheEntry) error) error {
	if journal == nil {
		return errors.New("operation journal required for preparation recovery")
	}
	return s.removeCache(ctx, cacheQuery{prune: true, all: all, journal: journal}, confirm)
}

func (s *Store) removeCache(ctx context.Context, q cacheQuery, confirm func([]CacheEntry) error) error {
	if confirm == nil {
		return errors.New("cache removal requires confirmation")
	}
	targets, err := s.reviewCache(ctx, q, nil)
	if err != nil || len(targets) == 0 {
		return err
	}
	if err := confirm(cacheRows(targets)); err != nil {
		return err
	}
	_, err = s.reviewCache(ctx, q, targets)
	return err
}

// Every review starts from disk. Hold reference locks through withdrawal,
// never across the user's decision or the unpack of another image.
func (s *Store) reviewCache(ctx context.Context, q cacheQuery, approved []cacheTarget) ([]cacheTarget, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if _, err := os.Lstat(filepath.Join(s.root, "cache")); errors.Is(err, os.ErrNotExist) && approved == nil {
		return nil, nil
	}
	if err := s.cachePaths(); err != nil {
		return nil, err
	}
	locks := map[string]*storage.Lock{}
	defer func() {
		for _, l := range locks {
			l.Close()
		}
	}()
	var targets []cacheTarget
	visit := func(dir, ref string, stage *preparation, incomplete bool) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		if !validReference(ref) {
			return errCache
		}
		if locks[ref] == nil {
			lock, err := s.lockCache(ref)
			if err != nil {
				return err
			}
			locks[ref] = lock
		}
		t := cacheTarget{dir: dir, stage: stage, entry: CacheEntry{Reference: ref, Incomplete: incomplete}}
		if err := t.inspect(locks[ref]); err != nil {
			return err
		}
		targets = append(targets, t)
		return nil
	}
	if err := s.visitCache(q, visit); err != nil {
		return nil, err
	}
	selected, err := s.selectCache(ctx, q, targets)
	if err != nil || approved == nil {
		return selected, err
	}
	if !reflect.DeepEqual(approved, selected) {
		return nil, errors.New("cache targets changed; review them again")
	}
	for _, l := range locks {
		if err := l.Check(); err != nil {
			return nil, err
		}
	}
	if err := s.withdraw(ctx, selected); err != nil {
		return nil, err
	}
	for _, t := range selected {
		if t.stage != nil {
			if err := t.stage.discard(ctx, q.journal); err != nil {
				return nil, err
			}
		} else if err := discardRoot(t.dir, t.root); err != nil {
			return nil, err
		}
	}
	return nil, nil
}

func (s *Store) visitCache(q cacheQuery, visit func(string, string, *preparation, bool) error) error {
	for _, scope := range []string{"builtin", "global", "workspace"} {
		if q.only != "" && !strings.HasPrefix(q.only, scope+"/") {
			continue
		}
		base := s.cachePath(scope)
		_, names, err := cacheDirectory(base)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return err
		}
		for _, name := range names {
			ref := scope + "/" + name
			if q.only != "" && ref != q.only {
				continue
			}
			if err := visit(filepath.Join(base, name), ref, nil, false); err != nil {
				return err
			}
		}
	}
	if q.prune {
		return s.visitPreparations(visit)
	}
	return nil
}

func (s *Store) selectCache(ctx context.Context, q cacheQuery, targets []cacheTarget) ([]cacheTarget, error) {
	lock, err := s.lock(unix.LOCK_SH | unix.LOCK_NB)
	if err != nil {
		return nil, err
	}
	idx, err := s.index()
	lock.Close()
	if err != nil {
		return nil, err
	}
	var selected []cacheTarget
	for _, t := range targets {
		t.indexed = lookup(idx, t.entry.Reference).Digest
		t.entry.Current = !t.entry.Incomplete && t.indexed == t.entry.Manifest
		if !q.all {
			if t.entry.Current {
				continue
			}
			// A superseding index entry alone does not prove a usable image.
			if !t.entry.Incomplete && t.indexed != "" {
				p, err := s.Pin(ctx, t.entry.Reference)
				if err != nil {
					return nil, err
				}
				if err := p.Close(); err != nil {
					return nil, err
				}
				if p.Manifest.Digest != t.indexed {
					return nil, errCache
				}
			}
		}
		if q.prune || q.only != "" {
			if err := vm.CheckDetached(t.disk); err != nil {
				return nil, err
			}
		}
		selected = append(selected, t)
	}
	return selected, nil
}

// Recheck the entire set before moving any root. Only the atomic withdrawals
// need the OCI lock. Interrupted removals remain verifiable in private staging.
func (s *Store) withdraw(ctx context.Context, targets []cacheTarget) error {
	lock, err := s.lock(unix.LOCK_EX | unix.LOCK_NB)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := s.index()
	if err != nil {
		return err
	}
	for _, t := range targets {
		if lookup(idx, t.entry.Reference).Digest != t.indexed {
			return errCache
		}
		if t.stage == nil {
			if err := t.version.check(t.dir); err != nil {
				return err
			}
		}
		if err := vm.CheckDetached(t.disk); err != nil {
			return err
		}
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	for i, t := range targets {
		if t.entry.Incomplete {
			continue
		}
		path := s.stagePath(newPreparationID())
		if err := unix.RenamexNp(t.dir, path, unix.RENAME_EXCL); err != nil {
			return err
		}
		targets[i].dir = path
	}
	return nil
}

func (t *cacheTarget) inspect(lock *storage.Lock) error {
	id, err := lock.Identity()
	if err != nil {
		return err
	}
	if t.stage != nil {
		t.root, err = t.stage.recoverable(id)
		t.disk = t.stage.disk
		t.entry.Manifest = t.stage.owner.Manifest
	} else {
		t.version, err = rootSnapshot(t.dir)
		if err != nil {
			return err
		}
		t.root, err = verifyRoot(t.dir, t.entry.Reference, id)
		t.disk = t.root.disk(t.dir)
		t.entry.Manifest = t.root.Manifest
	}
	if err != nil {
		return err
	}
	f, err := regular(t.disk.Path)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || storage.Identity(info) != t.disk.ID {
		return errCache
	}
	t.entry.LogicalBytes = info.Size()
	t.entry.AllocatedBytes = info.Sys().(*syscall.Stat_t).Blocks * 512
	t.entry.ExclusiveBytes = exclusiveBytes(f, t.entry.AllocatedBytes)
	if !t.entry.Incomplete {
		dir, err := storage.PrivateDirectory(t.dir)
		if err != nil {
			return err
		}
		defer dir.Close()
		t.entry.LastUsed, err = lastUse(dir, t.root, false)
		if err != nil {
			slog.Warn("unknown prepared cache last use", "reference", t.entry.Reference, "error", err)
		}
	}
	return nil
}
