package state

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

// Detached must positively establish that this run's VM stopped and its disk
// detached. A timeout, lost socket or unavailable VM status is not proof.
type Detached func(Record) error

func (s *Store) Recover(ctx context.Context, expected Record, detached Detached) error {
	id := expected.Workspace.ID
	if _, err := s.read(id); err != nil {
		return err
	}
	lock, err := storage.TryLock(s.lockPath(id))
	if err != nil {
		return err
	}
	defer lock.Close()
	o := Owner{store: s, lock: lock, record: expected.copy()}
	if err := o.check(); err != nil {
		return err
	}
	previous := expected.Host
	if err := unix.Kill(previous.PID, 0); !errors.Is(err, unix.ESRCH) {
		current, err := process(previous.PID)
		if err != nil || current == previous {
			return errors.Join(ErrRecovery, err)
		}
	}
	return o.cleanup(ctx, detached, (*os.File).Sync)
}

// Finish releases the lifecycle lock only after cleanup. Close the listener
// first. On failure, retain ownership until shutdown or retry Finish.
func (o *Owner) Finish(ctx context.Context, detached Detached) error {
	return o.finish(ctx, detached, (*os.File).Sync)
}

func (o *Owner) finish(ctx context.Context, detached Detached, syncParent func(*os.File) error) error {
	o.mu.Lock()
	defer o.mu.Unlock()
	if err := o.cleanup(ctx, detached, syncParent); err != nil {
		return err
	}
	return o.lock.Close()
}

type resource struct {
	path string
	id   storage.FileID
	mode os.FileMode
	size int64
}

func (n resource) check() error {
	info, err := os.Lstat(n.path)
	if err != nil {
		return err
	}
	stat := info.Sys().(*syscall.Stat_t)
	if storage.Identity(info) != n.id || stat.Uid != uint32(os.Geteuid()) || info.Mode() != n.mode ||
		!info.IsDir() && stat.Nlink != 1 || info.Mode().IsRegular() && info.Size() != n.size {
		return fmt.Errorf("%w: changed resource %s", ErrRecovery, n.path)
	}
	return nil
}

func (s *Store) resources(r Record) ([]resource, error) {
	dir := s.runtimePath(r.Workspace.ID)
	var nodes []resource
	if r.Socket != "" {
		if r.Socket != s.socketPath(r) {
			return nil, ErrRecovery
		}
		nodes = append(nodes, resource{r.Socket, r.SocketID, os.ModeSocket | 0600, 0})
		if parent := filepath.Dir(r.Socket); parent != dir {
			nodes = append(nodes, resource{parent, r.SocketDir, os.ModeDir | 0700, 0})
		}
	}
	if r.Disk.Path != "" {
		if r.Disk.Path != filepath.Join(dir, "disk.ext4") || r.Disk.ReadOnly {
			return nil, ErrRecovery
		}
		images := filepath.Join(dir, "images")
		for _, image := range r.Images {
			digest, ok := strings.CutSuffix(filepath.Base(image.Path), ".ext4")
			if !ok || !workspacePattern.MatchString(digest) || !image.ReadOnly || image.Path != filepath.Join(images, digest+".ext4") {
				return nil, ErrRecovery
			}
			nodes = append(nodes, resource{image.Path, image.ID, 0400, image.Size})
		}
		nodes = append(nodes, resource{images, r.ImageDir, os.ModeDir | 0700, 0}, resource{r.Disk.Path, r.Disk.ID, 0600, r.Disk.Size})
	} else if r.BootID != "" || len(r.Images) != 0 {
		return nil, ErrRecovery
	}
	nodes = append(nodes, resource{dir, r.Runtime, os.ModeDir | 0700, 0})
	known := make(map[string]bool)
	var present []resource
	for _, n := range nodes {
		err := n.check()
		// Closing a Unix listener may already have unlinked the socket.
		if (r.Removing || n.path == r.Socket) && errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, errors.Join(ErrRecovery, err)
		}
		known[n.path] = true
		present = append(present, n)
		if n.mode.IsDir() {
			entries, err := os.ReadDir(n.path)
			if err != nil {
				return nil, err
			}
			for _, entry := range entries {
				if !known[filepath.Join(n.path, entry.Name())] {
					return nil, fmt.Errorf("%w: unexpected contents in %s", ErrRecovery, n.path)
				}
			}
		}
	}
	return present, nil
}

func (o *Owner) cleanup(ctx context.Context, detached Detached, syncParent func(*os.File) error) error {
	if err := o.check(); err != nil {
		return err
	}
	nodes, err := o.store.resources(o.record)
	if err != nil {
		return err
	}
	for _, n := range nodes {
		if n.path == o.record.Disk.Path {
			if detached == nil {
				return fmt.Errorf("%w: disk detachment not confirmed", ErrRecovery)
			}
			if err := detached(o.record.copy()); err != nil {
				return errors.Join(ErrRecovery, err)
			}
		}
	}
	// Never hold global admission across VM inspection. A proof is usable
	// only for the exact record, lock and files checked before inspection.
	guard, err := o.store.guard(ctx, "admission")
	if err != nil {
		return err
	}
	defer guard.Close()
	if err := o.check(); err != nil {
		return err
	}
	nodes, err = o.store.resources(o.record)
	if err != nil {
		return err
	}
	path := o.store.recordPath(o.record.Workspace.ID)
	if !o.record.Removing {
		next := o.record.copy()
		next.Removing = true
		if err := saveRecord(path, next); err != nil {
			return err
		}
		o.record = next
	}
	for _, n := range nodes {
		if err := n.check(); err != nil {
			return err
		}
		if err := removeAndSync(n.path, n.mode.IsDir(), syncParent); err != nil {
			return err
		}
	}
	if err := o.check(); err != nil {
		return err
	}
	if err := o.store.RemoveOperations(ctx, o.record.RunID); err != nil {
		return err
	}
	return removeAndSync(path, false, syncParent)
}

func removeAndSync(path string, directory bool, syncParent func(*os.File) error) error {
	dir, err := os.OpenFile(filepath.Dir(path), unix.O_NOFOLLOW_ANY|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer dir.Close()
	flags := 0
	if directory {
		flags = unix.AT_REMOVEDIR
	}
	if err := unix.Unlinkat(int(dir.Fd()), filepath.Base(path), flags); err != nil {
		return err
	}
	return syncParent(dir)
}
