package image

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"slices"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
)

// Collect verifies reachability before taking the write lock. If another
// process changed a binding in the meantime, its own collection takes over.
func (s *Store) Collect(ctx context.Context) error {
	rows, err := s.List(ctx)
	if err != nil {
		return err
	}
	lock, err := s.lock(unix.LOCK_EX)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := s.index()
	if err != nil {
		return err
	}
	if len(idx.Manifests) != len(rows) {
		return nil
	}
	live := map[digest.Digest]bool{}
	for _, p := range rows {
		if !reflect.DeepEqual(lookup(idx, p.Reference), p.Manifest) {
			return nil
		}
		for _, d := range p.blobs() {
			live[d.Digest] = true
		}
	}
	if _, err := os.Lstat(s.dir); errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	// A previous publisher may have exited between rename and directory sync.
	if err := s.flush(s.dir, filepath.Dir(s.dir)); err != nil {
		return err
	}
	store, err := local.NewStore(s.dir)
	if err != nil {
		return err
	}
	return store.Walk(ctx, func(info content.Info) error {
		if err := ctx.Err(); err != nil {
			return err
		}
		if live[info.Digest] || !validDigest(info.Digest) {
			return nil
		}
		file, err := regular(blobPath(s.dir, info.Digest))
		if err != nil {
			return err
		}
		defer file.Close()
		err = unix.Flock(int(file.Fd()), unix.LOCK_EX|unix.LOCK_NB)
		if errors.Is(err, unix.EWOULDBLOCK) {
			return nil
		}
		if err != nil {
			return err
		}
		return os.Remove(file.Name())
	})
}

// A completed index replacement remains a success even if cleanup must be
// retried. Returning a publication failure could cause a second solve.
func (s *Store) collectAfterCommit(ctx context.Context) {
	if err := s.Collect(ctx); err != nil {
		slog.Warn("image update committed; could not collect unused blobs", "error", err)
	}
}

func (s *Store) Remove(ctx context.Context, expected Packed) error {
	p, err := s.Pin(ctx, expected.Reference)
	if err != nil {
		return err
	}
	if err := p.Close(); err != nil {
		return err
	}
	if err := s.removeReference(ctx, expected); err != nil {
		return err
	}
	s.collectAfterCommit(ctx)
	return nil
}

func (s *Store) removeReference(ctx context.Context, expected Packed) error {
	lock, err := s.lock(unix.LOCK_EX)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := s.index()
	if err != nil {
		return err
	}
	if expected.Manifest.Digest == "" || !reflect.DeepEqual(lookup(idx, expected.Reference), expected.Manifest) {
		return errors.New("image changed before removal")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	idx.Manifests = slices.DeleteFunc(idx.Manifests, func(d oci.Descriptor) bool { return d.Annotations[oci.AnnotationRefName] == expected.Reference })
	dir, err := os.MkdirTemp(s.dir, ".remove-")
	if err != nil {
		return err
	}
	defer os.Remove(dir)
	file := filepath.Join(dir, "index.json")
	defer os.Remove(file)
	if err := s.writeIndex(dir, idx); err != nil {
		return err
	}
	if err := s.flush(dir); err != nil {
		return err
	}
	return s.commitRename(file, filepath.Join(s.dir, "index.json"))
}
