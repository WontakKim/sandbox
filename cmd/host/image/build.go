package image

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
)

const Platform = "linux/arm64"

// Public tags are part of the captured recipe, not a reason for a network
// request during reuse. Managed parents resolve to verified manifest digests.
func (d *Definition) InputDigest(parent digest.Digest) digest.Digest {
	h := sha256.New()
	fmt.Fprintf(h, "%s\x00%s\x00%s\x00%s", Platform, d.ref, digest.FromBytes(d.recipe), parent)
	for _, path := range d.sources {
		fmt.Fprintf(h, "\x00%s\x00%s", path, digest.FromBytes(d.files[path]))
	}
	return digest.NewDigest(digest.SHA256, h)
}

type Build struct {
	Current    *Pin
	store      *Store
	definition *Definition
	parent     *Pin
	previous   oci.Descriptor
	input      digest.Digest
	closed     bool
}

func (b *Build) Close() error {
	b.closed = true
	var err error
	if b.Current != nil {
		err = b.Current.Close()
	}
	if b.parent != nil {
		err = errors.Join(err, b.parent.Close())
	}
	return err
}

// Select requires an already published managed parent. A nil Current calls for
// a build. An explicit build can stage new inputs even when Current is set.
func (s *Store) Select(ctx context.Context, d *Definition) (*Build, error) {
	if d == nil || !validReference(d.ref) || d.ref == d.parent {
		return nil, errors.New("invalid image definition or self-reference")
	}
	lock, err := s.lock(unix.LOCK_SH)
	if err != nil {
		return nil, err
	}
	idx, err := s.index()
	if err != nil {
		lock.Close()
		return nil, err
	}
	b := &Build{store: s, definition: d, previous: lookup(idx, d.ref)}
	var parentDigest digest.Digest
	if d.parent != "" {
		parent := lookup(idx, d.parent)
		if parent.Digest == "" {
			lock.Close()
			return nil, fmt.Errorf("missing parent %q; build the parent first", d.parent)
		}
		b.parent, err = s.pinLocked(parent)
		if err != nil {
			lock.Close()
			return nil, err
		}
		parentDigest = parent.Digest
	}
	if b.previous.Digest != "" {
		b.Current, err = s.pinLocked(b.previous)
	}
	lock.Close()
	if err != nil {
		b.Close()
		return nil, err
	}
	b.input = d.InputDigest(parentDigest)
	for _, p := range []*Pin{b.parent, b.Current} {
		if p == nil {
			continue
		}
		if err := p.verifyLayers(ctx, s.dir); err != nil {
			b.Close()
			return nil, err
		}
	}
	if b.Current != nil {
		switch {
		case b.Current.InputDigest != b.input:
			err = b.Current.Close()
			b.Current = nil
		case b.Current.Parent != d.parent || b.Current.ParentDigest != parentDigest:
			err = errors.New("stored image has inconsistent parent metadata")
		default:
			err = b.checkOutput(&b.Current.Packed)
		}
		if err != nil {
			b.Close()
			return nil, err
		}
	}
	return b, nil
}

type Inputs struct {
	ContextDir, ParentName string
	ParentDigest           digest.Digest
	Parent, Output         content.Store
	DownloadCA             []byte
	build                  *Build
	outputDir              string
}

func writeNew(path string, data []byte, mode os.FileMode) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return err
	}
	if err = f.Chmod(mode); err == nil {
		_, err = f.Write(data)
	}
	return errors.Join(err, f.Close())
}

func stageStore(dir string, p *Pin) (content.Store, error) {
	if err := os.Mkdir(dir, 0700); err != nil {
		return nil, err
	}
	if p != nil {
		if err := os.MkdirAll(filepath.Join(dir, "blobs/sha256"), 0700); err != nil {
			return nil, err
		}
		for _, file := range p.files {
			target := filepath.Join(dir, "blobs/sha256", filepath.Base(file.Name()))
			if err := unix.Fclonefileat(int(file.Fd()), unix.AT_FDCWD, target, 0); err != nil && !errors.Is(err, os.ErrExist) {
				return nil, fmt.Errorf("clone approved parent blob: %w", err)
			}
		}
	}
	return local.NewStore(dir)
}

// Stage writes only the captured context and private parent/output clones.
// The caller owns the operation directory, including cleanup after any failure.
func (b *Build) Stage(operation string, authorizedDownloadCA []byte) (*Inputs, error) {
	if b.closed {
		return nil, errors.New("image selection is closed")
	}
	dir, err := checkedDirectory(operation)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	info, err := dir.Stat()
	if err != nil {
		return nil, err
	}
	if info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("build staging directory must be private")
	}
	in := &Inputs{ContextDir: filepath.Join(operation, "context"), outputDir: filepath.Join(operation, "output"), build: b}
	if err := os.Mkdir(in.ContextDir, 0700); err != nil {
		return nil, err
	}
	d := b.definition
	if err := writeNew(filepath.Join(in.ContextDir, "Containerfile"), d.recipe, 0600); err != nil {
		return nil, err
	}
	for path, data := range d.files {
		target := filepath.Join(in.ContextDir, path)
		if err := os.MkdirAll(filepath.Dir(target), 0755); err != nil {
			return nil, err
		}
		if err := writeNew(target, data, 0644); err != nil {
			return nil, err
		}
	}
	if d.downloadCA {
		in.DownloadCA = slices.Clone(authorizedDownloadCA)
	}
	if b.parent != nil {
		_, in.ParentName, _ = strings.Cut(b.parent.Reference, "/")
		in.ParentDigest = b.parent.Manifest.Digest
		in.Parent, err = stageStore(filepath.Join(operation, "parent"), b.parent)
		if err != nil {
			return nil, err
		}
	}
	in.Output, err = stageStore(in.outputDir, b.parent)
	if err != nil {
		return nil, err
	}
	return in, nil
}
