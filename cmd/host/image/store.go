package image

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"github.com/opencontainers/go-digest"
	"github.com/opencontainers/image-spec/specs-go"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
)

const (
	inputKey        = "sbx.input.digest"
	parentKey       = "sbx.parent.name"
	parentDigestKey = "sbx.parent.digest"
)

var ErrCommitUncertain = errors.New("image index replaced but durability is unconfirmed; inspect images before retrying")

type Store struct {
	root, dir string
	identity  os.FileInfo
	sync      func(*os.File) error
}

// Open uses the private sbx root. Inspection does not initialize storage.
func Open(root string) (*Store, error) {
	dir, err := checkedDirectory(root)
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	identity, err := dir.Stat()
	if err != nil {
		return nil, err
	}
	return &Store{root: root, dir: filepath.Join(root, "images/store"), identity: identity, sync: (*os.File).Sync}, nil
}

func (s *Store) lock(mode int) (*os.File, error) {
	dir, err := checkedDirectory(s.root)
	if err != nil {
		return nil, err
	}
	if err := unix.Flock(int(dir.Fd()), mode); err != nil {
		dir.Close()
		return nil, err
	}
	locked, err := dir.Stat()
	if err != nil {
		dir.Close()
		return nil, err
	}
	current, err := os.Lstat(s.root)
	if err != nil || !os.SameFile(locked, s.identity) || !os.SameFile(locked, current) {
		dir.Close()
		return nil, errors.New("image storage root changed while acquiring the lock")
	}
	return dir, nil
}

func namedReference(ref string) bool {
	_, name, _ := strings.Cut(ref, "/")
	resolved, err := Reference(name)
	return err == nil && ref == resolved
}

func validReference(ref string) bool { return namedReference(ref) || workspaceRef.MatchString(ref) }

func (s *Store) index() (oci.Index, error) {
	empty := oci.Index{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageIndex, Manifests: []oci.Descriptor{}}
	for _, dir := range []string{filepath.Dir(s.dir), s.dir} {
		f, err := checkedDirectory(dir)
		if errors.Is(err, os.ErrNotExist) {
			return empty, nil
		}
		if err != nil {
			return oci.Index{}, err
		}
		info, err := f.Stat()
		f.Close()
		if err != nil {
			return oci.Index{}, err
		}
		if dir == s.dir && info.Mode().Perm()&0077 != 0 {
			return oci.Index{}, errors.New("image store must be private")
		}
	}
	layout, err := metadata(filepath.Join(s.dir, "oci-layout"))
	if err != nil {
		return oci.Index{}, err
	}
	var header oci.ImageLayout
	if err := decodeMetadata(layout, &header, true); err != nil || header.Version != oci.ImageLayoutVersion {
		return oci.Index{}, errors.New("invalid OCI layout")
	}
	data, err := metadata(filepath.Join(s.dir, "index.json"))
	if err != nil {
		return oci.Index{}, err
	}
	var idx oci.Index
	if err := decodeMetadata(data, &idx, true); err != nil || idx.SchemaVersion != 2 || idx.MediaType != oci.MediaTypeImageIndex || idx.Manifests == nil || idx.ArtifactType != "" || idx.Subject != nil {
		return oci.Index{}, errors.New("invalid OCI image index")
	}
	seen := make(map[string]bool)
	for _, d := range idx.Manifests {
		a := d.Annotations
		ref, parent := a[oci.AnnotationRefName], a[parentKey]
		if !localDescriptor(d) || !linuxARM64(d.Platform) || d.MediaType != oci.MediaTypeImageManifest || !validReference(ref) || seen[ref] || !validDigest(digest.Digest(a[inputKey])) {
			return oci.Index{}, fmt.Errorf("invalid or duplicate image reference %q", ref)
		}
		if parent != "" || a[parentDigestKey] != "" {
			if !namedReference(parent) || parent == ref || !validDigest(digest.Digest(a[parentDigestKey])) {
				return oci.Index{}, fmt.Errorf("invalid parent of %q", ref)
			}
		}
		seen[ref] = true
	}
	return idx, nil
}

func lookup(idx oci.Index, ref string) oci.Descriptor {
	for _, d := range idx.Manifests {
		if d.Annotations[oci.AnnotationRefName] == ref {
			return d
		}
	}
	return oci.Descriptor{}
}

// Each selected blob carries its own shared flock. A process exit releases all
// pins without needing recovery records or a global lock during a solve/unpack.
type Pin struct {
	Packed
	files []*os.File
}

func (p *Pin) Close() error {
	var err error
	for _, file := range p.files {
		err = errors.Join(err, file.Close())
	}
	p.files = nil
	return err
}

func (p *Pin) LayerPath(i int) (string, error) {
	if len(p.files) == 0 || i < 0 || i >= len(p.Layers) {
		return "", errors.New("layer not pinned")
	}
	return p.files[i+2].Name(), nil
}

func (s *Store) pinLocked(d oci.Descriptor) (*Pin, error) {
	packed, err := readPacked(s.dir, d)
	if err != nil {
		return nil, err
	}
	a := d.Annotations
	packed.Reference, packed.InputDigest = a[oci.AnnotationRefName], digest.Digest(a[inputKey])
	packed.Parent, packed.ParentDigest = a[parentKey], digest.Digest(a[parentDigestKey])
	if name, ok := strings.CutPrefix(packed.Reference, "builtin/"); ok {
		def, err := Builtin(name)
		if err != nil {
			return nil, err
		}
		if def.parent != packed.Parent || !slices.Equal(def.command, packed.Config.Config.Cmd) {
			return nil, errors.New("unexpected builtin parent or startup command")
		}
	}
	p := &Pin{Packed: *packed}
	for _, desc := range packed.blobs() {
		file, err := regular(blobPath(s.dir, desc.Digest))
		if err != nil {
			p.Close()
			return nil, err
		}
		p.files = append(p.files, file)
		if err := unix.Flock(int(file.Fd()), unix.LOCK_SH|unix.LOCK_NB); err != nil {
			p.Close()
			return nil, err
		}
	}
	return p, nil
}

func (s *Store) Pin(ctx context.Context, ref string) (*Pin, error) {
	if !validReference(ref) {
		return nil, errors.New("invalid image reference")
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
	d := lookup(idx, ref)
	if d.Digest == "" {
		lock.Close()
		return nil, fmt.Errorf("image %q: %w", ref, os.ErrNotExist)
	}
	p, err := s.pinLocked(d)
	lock.Close()
	if err != nil {
		return nil, err
	}
	if err := p.verifyLayers(ctx, s.dir); err != nil {
		p.Close()
		return nil, err
	}
	return p, nil
}

func (s *Store) List(ctx context.Context) ([]Packed, error) {
	lock, err := s.lock(unix.LOCK_SH)
	if err != nil {
		return nil, err
	}
	idx, err := s.index()
	lock.Close()
	if err != nil {
		return nil, err
	}
	var result []Packed
	var issues []error
	for _, desc := range idx.Manifests {
		ref := desc.Annotations[oci.AnnotationRefName]
		p, err := s.Pin(ctx, ref)
		if err != nil {
			issues = append(issues, fmt.Errorf("%s: %w", ref, err))
			continue
		}
		result = append(result, p.Packed)
		p.Close()
	}
	return result, errors.Join(issues...)
}
