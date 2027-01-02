package image

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"slices"

	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
)

func (b *Build) checkOutput(p *Packed) error {
	cmd := b.definition.command
	if b.parent != nil {
		prefix := b.parent.Config.RootFS.DiffIDs
		ids := p.Config.RootFS.DiffIDs
		if len(ids) < len(prefix) || !slices.Equal(prefix, ids[:len(prefix)]) {
			return errors.New("image does not inherit the approved parent layers in order")
		}
		if cmd == nil {
			cmd = b.parent.Config.Config.Cmd
		}
	}
	if cmd != nil && !slices.Equal(cmd, p.Config.Config.Cmd) {
		return errors.New("unexpected image command")
	}
	return nil
}

func (b *Build) descriptor(p *Packed) oci.Descriptor {
	a := map[string]string{oci.AnnotationRefName: b.definition.ref, inputKey: string(b.input)}
	if b.parent != nil {
		a[parentKey] = b.parent.Reference
		a[parentDigestKey] = string(b.parent.Manifest.Digest)
	}
	return oci.Descriptor{MediaType: oci.MediaTypeImageManifest, Digest: p.Manifest.Digest, Size: p.Manifest.Size, Annotations: a, Platform: &oci.Platform{OS: "linux", Architecture: "arm64"}}
}

// Seal the selected export in a private APFS clone. Verify the exact files
// that will be registered, never mutable files still visible to a session.
func (in *Inputs) seal(ctx context.Context, root digest.Digest, dir string) (*Packed, error) {
	p, err := readOutput(in.outputDir, root)
	if err != nil {
		return nil, err
	}
	if err := os.Mkdir(dir, 0700); err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Join(dir, "blobs/sha256"), 0700); err != nil {
		return nil, err
	}
	seen := make(map[digest.Digest]bool)
	for _, d := range p.blobs() {
		if seen[d.Digest] {
			continue
		}
		seen[d.Digest] = true
		file, err := regular(blobPath(in.outputDir, d.Digest))
		if err != nil {
			return nil, err
		}
		err = unix.Fclonefileat(int(file.Fd()), unix.AT_FDCWD, blobPath(dir, d.Digest), 0)
		file.Close()
		if err != nil {
			return nil, fmt.Errorf("clone exported blob: %w", err)
		}
	}
	p, err = verifyOutput(ctx, dir, p.Manifest.Digest)
	if err != nil {
		return nil, err
	}
	for id := range seen {
		if err := in.build.store.flush(blobPath(dir, id)); err != nil {
			return nil, err
		}
	}
	return p, in.build.store.flush(filepath.Join(dir, "blobs/sha256"), filepath.Join(dir, "blobs"))
}

// A digest-shaped filename is not evidence that an existing blob is safe
// to reuse. Recheck its identity after acquiring the publication lock.
func (s *Store) existing(ctx context.Context, p *Packed) (map[digest.Digest]unix.Stat_t, error) {
	verified := make(map[digest.Digest]unix.Stat_t)
	for _, d := range p.blobs() {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		f, err := regular(blobPath(s.dir, d.Digest))
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		var st unix.Stat_t
		if err := unix.Fstat(int(f.Fd()), &st); err != nil {
			f.Close()
			return nil, err
		}
		id, err := digest.FromReader(f)
		f.Close()
		if err != nil {
			return nil, err
		}
		if id != d.Digest || st.Size != d.Size {
			return nil, fmt.Errorf("corrupt existing OCI blob %s", d.Digest)
		}
		verified[id] = st
	}
	return verified, nil
}

// Publish must only be called after a successful solve and export. It never
// receives a global store handle or reference name from the builder.
func (in *Inputs) Publish(ctx context.Context, root digest.Digest) error {
	b := in.build
	if b == nil || b.closed {
		return errors.New("image selection is closed")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	dir := filepath.Join(filepath.Dir(in.outputDir), "verified")
	p, err := in.seal(ctx, root, dir)
	if err != nil {
		return err
	}
	if err := b.checkOutput(p); err != nil {
		return err
	}
	existing, err := b.store.existing(ctx, p)
	if err != nil {
		return err
	}
	if err := b.commit(ctx, dir, p, existing); err != nil {
		if errors.Is(err, ErrCommitUncertain) {
			return errors.Join(err, b.Close())
		}
		return err
	}
	if err := b.Close(); err != nil {
		slog.Warn("image published; could not release blob pins", "error", err)
	}
	b.store.collectAfterCommit(ctx)
	return nil
}

func (b *Build) commit(ctx context.Context, dir string, p *Packed, existing map[digest.Digest]unix.Stat_t) error {
	s := b.store
	lock, err := s.lock(unix.LOCK_EX)
	if err != nil {
		return err
	}
	defer lock.Close()
	idx, err := s.index()
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(lookup(idx, b.definition.ref), b.previous) || (b.parent != nil && !reflect.DeepEqual(lookup(idx, b.parent.Reference), b.parent.Manifest)) {
		return errors.New("image or parent changed during build; retry")
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	idx.Manifests = slices.DeleteFunc(idx.Manifests, func(d oci.Descriptor) bool { return d.Annotations[oci.AnnotationRefName] == b.definition.ref })
	idx.Manifests = append(idx.Manifests, b.descriptor(p))
	if err := s.writeIndex(dir, idx); err != nil {
		return err
	}
	if _, err := os.Lstat(s.dir); errors.Is(err, os.ErrNotExist) {
		if err := os.Mkdir(filepath.Dir(s.dir), 0700); err != nil && !errors.Is(err, os.ErrExist) {
			return err
		}
		if err := os.Mkdir(filepath.Join(dir, "ingest"), 0700); err != nil {
			return err
		}
		if err := writeNew(filepath.Join(dir, "oci-layout"), []byte(`{"imageLayoutVersion":"1.0.0"}`), 0600); err != nil {
			return err
		}
		if err := s.flush(filepath.Join(dir, "oci-layout"), filepath.Join(dir, "ingest"), dir, s.root); err != nil {
			return err
		}
		return s.commitRename(dir, s.dir)
	} else if err != nil {
		return err
	}
	for _, sub := range []string{"blobs", "blobs/sha256"} {
		dir, err := checkedDirectory(filepath.Join(s.dir, sub))
		if err != nil {
			return err
		}
		dir.Close()
	}
	added := map[digest.Digest]bool{}
	for _, d := range p.blobs() {
		target := blobPath(s.dir, d.Digest)
		if st, ok := existing[d.Digest]; ok {
			var now unix.Stat_t
			if err := unix.Lstat(target, &now); err != nil || !sameVersion(st, now) {
				return errors.New("existing blob changed during publication")
			}
		} else if !added[d.Digest] {
			if err := unix.RenamexNp(blobPath(dir, d.Digest), target, unix.RENAME_EXCL); err != nil {
				return fmt.Errorf("register OCI blob: %w", err)
			}
			added[d.Digest] = true
		}
	}
	if err := s.flush(filepath.Join(s.dir, "blobs/sha256"), filepath.Join(dir, "blobs/sha256"), dir); err != nil {
		return err
	}
	return s.commitRename(filepath.Join(dir, "index.json"), filepath.Join(s.dir, "index.json"))
}

func (s *Store) flush(paths ...string) error {
	for _, path := range paths {
		fd, err := unix.Open(path, unix.O_CLOEXEC|unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
		if err != nil {
			return &os.PathError{Op: "open for sync", Path: path, Err: err}
		}
		file := os.NewFile(uintptr(fd), path)
		if err := errors.Join(s.sync(file), file.Close()); err != nil {
			return fmt.Errorf("sync image data: %w", err)
		}
	}
	return nil
}

// After rename, neither retry nor collection is safe until the new directory
// entries are durable. The caller must distinguish this from a failed build.
func (s *Store) commitRename(src, dst string) error {
	if err := os.Rename(src, dst); err != nil {
		return err
	}
	if err := s.flush(filepath.Dir(dst), filepath.Dir(src)); err != nil {
		return errors.Join(ErrCommitUncertain, err)
	}
	return nil
}

func (s *Store) writeIndex(dir string, idx oci.Index) error {
	data, err := json.Marshal(idx)
	if err != nil {
		return err
	}
	if len(data) > 16<<20 {
		return errors.New("image index exceeds 16 MiB")
	}
	file := filepath.Join(dir, "index.json")
	if err := writeNew(file, data, 0600); err != nil {
		return err
	}
	return s.flush(file)
}
