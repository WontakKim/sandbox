package state

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"unicode/utf8"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/storage"
)

func (s *Store) socketPath(r Record) string {
	path := filepath.Join(s.runtimePath(r.Workspace.ID), "host.sock")
	if len(path) >= len(unix.RawSockaddrUnix{}.Path) {
		return filepath.Join("/private/tmp", "sbx-"+r.RunID, "host.sock")
	}
	return path
}

// Listen registers a private workspace socket. The transport must supply a
// mode-0600 listener that verifies the OS peer on every accepted connection.
func (o *Owner) Listen(ctx context.Context, listen func(string) (net.Listener, error)) (net.Listener, error) {
	if listen == nil {
		return nil, errors.New("a peer-checking Host listener is required")
	}
	var listener net.Listener
	var temporary string
	var original storage.FileID
	err := o.update(ctx, func(r *Record) error {
		if r.Socket != "" {
			return errors.New("Host socket already registered")
		}
		r.Socket = o.store.socketPath(*r)
		dir := filepath.Dir(r.Socket)
		if dir != o.store.runtimePath(r.Workspace.ID) {
			if err := os.Mkdir(dir, 0700); err != nil {
				return err
			}
		}
		var err error
		r.SocketDir, err = directoryID(dir)
		if err != nil {
			return err
		}
		if dir != o.store.runtimePath(r.Workspace.ID) {
			temporary, original = dir, r.SocketDir
			rows, err := o.store.inventory()
			if err != nil {
				return err
			}
			if err := o.store.checkClaims(*r, rows); err != nil {
				return err
			}
		}
		listener, err = listen(r.Socket)
		if err != nil {
			return err
		}
		r.SocketID, err = fileID(r.Socket)
		if err != nil {
			return err
		}
		return o.store.checkSocket(*r)
	})
	if err != nil {
		if listener != nil {
			err = errors.Join(err, listener.Close())
		}
		if temporary != "" {
			if current, statErr := directoryID(temporary); statErr == nil && current == original {
				err = errors.Join(err, os.Remove(temporary))
			}
		}
		return nil, err
	}
	return listener, nil
}

func (s *Store) checkSocket(r Record) error {
	if r.Socket != s.socketPath(r) {
		return ErrRecovery
	}
	dir, err := directoryID(filepath.Dir(r.Socket))
	if err != nil || dir != r.SocketDir {
		return ErrRecovery
	}
	info, err := os.Lstat(r.Socket)
	if err != nil {
		return err
	}
	stat := info.Sys().(*syscall.Stat_t)
	if stat.Uid != uint32(os.Geteuid()) || stat.Nlink != 1 || info.Mode() != os.ModeSocket|0600 || storage.Identity(info) != r.SocketID {
		return ErrRecovery
	}
	return nil
}

// Verify checks local evidence before connecting. The caller must still verify
// the socket peer and the Host's RPC identity, including the Run ID.
func (s *Store) Verify(r Record) error {
	current, err := s.read(r.Workspace.ID)
	if err != nil || r.Removing || !reflect.DeepEqual(current, r) {
		return ErrRecovery
	}
	if _, err := s.resources(r); err != nil {
		return err
	}
	lock, err := storage.TryLock(s.lockPath(r.Workspace.ID))
	if err == nil {
		lock.Close()
		return ErrRecovery
	}
	if !errors.Is(err, storage.ErrBusy) {
		return err
	}
	host, err := process(r.Host.PID)
	if err != nil || host != r.Host {
		return ErrRecovery
	}
	return s.checkSocket(r)
}

func (o *Owner) CreateDisk(ctx context.Context, size, required int64) (storage.Disk, error) {
	var disk storage.Disk
	err := o.update(ctx, func(r *Record) error {
		if r.Disk.Path != "" {
			return errors.New("workspace already has a writable disk")
		}
		dir := o.store.runtimePath(r.Workspace.ID)
		var err error
		disk, err = storage.CreateDisk(filepath.Join(dir, "disk.ext4"), size, required)
		if err != nil {
			return err
		}
		r.Disk = disk
		images := filepath.Join(dir, "images")
		if err := os.Mkdir(images, 0700); err != nil {
			return err
		}
		r.ImageDir, err = directoryID(images)
		return err
	})
	return disk, err
}

func (o *Owner) SetBootID(ctx context.Context, boot string) error {
	return o.update(ctx, func(r *Record) error {
		if r.Disk.Path == "" || boot == "" || len(boot) > 128 || !utf8.ValidString(boot) || r.BootID != "" && r.BootID != boot {
			return errors.New("unexpected Guest boot identity")
		}
		r.BootID = boot
		return nil
	})
}

// CloneImage takes a verified, sealed cache disk under its publication lock.
// digest is the lowercase hex of the selected SHA-256 manifest digest.
func (o *Owner) CloneImage(ctx context.Context, source storage.Disk, digest string) (storage.Disk, error) {
	var clone storage.Disk
	err := o.update(ctx, func(r *Record) error {
		prepared := filepath.Join(o.store.root, "cache/prepared") + "/"
		if !workspacePattern.MatchString(digest) || !source.ReadOnly || !strings.HasPrefix(filepath.Clean(source.Path), prepared) {
			return errors.New("expected a sealed prepared image and a manifest digest")
		}
		if err := source.Check(); err != nil {
			return err
		}
		dir := filepath.Join(o.store.runtimePath(r.Workspace.ID), "images")
		if current, err := directoryID(dir); err != nil || current != r.ImageDir {
			return ErrRecovery
		}
		dst := filepath.Join(dir, digest+".ext4")
		for _, image := range r.Images {
			if image.Path == dst {
				clone = image
				return clone.Check()
			}
		}
		if err := storage.Clone(source.Path, dst, 0400); err != nil {
			return err
		}
		var err error
		clone, err = storage.InspectDisk(dst)
		if err != nil {
			return err
		}
		r.Images = append(r.Images, clone)
		return source.Check()
	})
	return clone, err
}
