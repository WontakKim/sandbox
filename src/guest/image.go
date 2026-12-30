package main

import (
	"archive/tar"
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"slices"
	"strings"
	"syscall"

	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/core/images"
	"github.com/containerd/containerd/v2/core/snapshots"
	"github.com/containerd/errdefs"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

var badImage = errors.New("local image does not match the pinned Linux arm64 generation")

type imageStore interface {
	ContentStore() content.Store
	ImageService() images.Store
	GetImage(context.Context, string) (client.Image, error)
	SnapshotService(string) snapshots.Snapshotter
}

func prepareImage(ctx context.Context, store imageStore, path string, id imageIdentity, requireEmpty func(context.Context) error) (string, error) {
	if err := requireEmpty(ctx); err != nil {
		return "", err
	}
	if _, err := localImage(ctx, store, path, id, true); err != nil {
		return "", err
	}
	parent, err := committedParent(ctx, store.SnapshotService(snapshotter), id)
	if err != nil {
		return "", err
	}
	return parent, requireEmpty(ctx)
}

func loadSlot(ctx context.Context, store imageStore, path string, r request) (client.Image, slotRecord, error) {
	img, err := localImage(ctx, store, path, r.Identity, r.Create && !r.Prepared)
	if err != nil {
		return nil, slotRecord{}, err
	}
	slot, err := bindSlot(ctx, store.SnapshotService(snapshotter), r.Slot, r.Identity, r.Create)
	return img, slot, err
}

func localImage(ctx context.Context, store imageStore, path string, id imageIdentity, fromArchive bool) (client.Image, error) {
	name := id.imageName()
	if fromArchive {
		f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		if fi, err := f.Stat(); err != nil || !fi.Mode().IsRegular() {
			return nil, badImage
		}
		blobs := store.ContentStore()
		target, err := importManifest(ctx, blobs, f, id)
		if err != nil {
			return nil, err
		}
		if _, err := images.SetChildrenLabels(blobs, images.ChildrenHandler(blobs))(ctx, target); err != nil {
			return nil, err
		}
		if _, err := store.ImageService().Create(ctx, images.Image{Name: name, Target: target}); err != nil && !errdefs.IsAlreadyExists(err) {
			return nil, err
		}
	}
	img, err := store.GetImage(ctx, name)
	if err != nil {
		return nil, err
	}
	if _, err := imageConfig(ctx, store.ContentStore(), img.Target(), id); err != nil {
		return nil, err
	}
	if fromArchive {
		if err := img.Unpack(ctx, snapshotter); err != nil {
			return nil, err
		}
	}
	return img, nil
}

type archiveFile interface {
	io.ReadSeeker
	io.ReaderAt
}

func validDigest(value string) bool {
	return strings.HasPrefix(value, "sha256:") && digest.Digest(value).Validate() == nil
}

// Apple may rewrite index.json when exporting a platform. Select the exact
// variant manifest, never a tag or a name supplied by the archive.
func importManifest(ctx context.Context, store content.Store, input archiveFile, expected imageIdentity) (oci.Descriptor, error) {
	var target oci.Descriptor
	if !validDigest(expected.Index) || !validDigest(expected.Manifest) {
		return target, badImage
	}
	blobs := map[digest.Digest]*io.SectionReader{}
	reader := tar.NewReader(input)
	for {
		header, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return target, err
		}
		name := strings.TrimPrefix(header.Name, "./")
		if !strings.HasPrefix(name, "blobs/sha256/") || header.Typeflag == tar.TypeDir {
			continue
		}
		key := digest.Digest("sha256:" + strings.TrimPrefix(name, "blobs/sha256/"))
		if header.Typeflag != tar.TypeReg || !validDigest(string(key)) || blobs[key] != nil {
			return target, badImage
		}
		offset, err := input.Seek(0, io.SeekCurrent)
		if err != nil {
			return target, err
		}
		blobs[key] = io.NewSectionReader(input, offset, header.Size)
	}
	manifest := blobs[digest.Digest(expected.Manifest)]
	if manifest == nil || manifest.Size() > maxRequest {
		return target, badImage
	}
	target = oci.Descriptor{Digest: digest.Digest(expected.Manifest), MediaType: oci.MediaTypeImageManifest, Size: manifest.Size()}
	write := func(desc oci.Descriptor) error {
		blob := blobs[desc.Digest]
		if blob == nil || blob.Size() != desc.Size || len(desc.URLs) > 0 || len(desc.Data) > 0 {
			return badImage
		}
		verifier := desc.Digest.Verifier()
		src := io.TeeReader(io.NewSectionReader(blob, 0, blob.Size()), verifier)
		ref := "sbx-" + desc.Digest.Encoded()
		if err := content.WriteBlob(ctx, store, ref, src, desc); err != nil {
			return errors.Join(err, store.Abort(ctx, ref))
		}
		// WriteBlob skips bytes already cached in the shared content store.
		if _, err := io.Copy(io.Discard, src); err != nil || !verifier.Verified() {
			return badImage
		}
		return nil
	}
	if err := write(target); err != nil {
		return target, err
	}
	var m oci.Manifest
	if json.NewDecoder(manifest).Decode(&m) != nil || m.SchemaVersion != 2 || m.Config.Size > maxRequest || len(m.Layers) != len(expected.Layers) || len(m.Layers) == 0 {
		return target, badImage
	}
	if m.MediaType != "" {
		target.MediaType = m.MediaType
	}
	if !images.IsManifestType(target.MediaType) || !images.IsConfigType(m.Config.MediaType) {
		return target, badImage
	}
	if err := write(m.Config); err != nil {
		return target, err
	}
	for _, layer := range m.Layers {
		if !images.IsLayerType(layer.MediaType) {
			return target, badImage
		}
		if err := write(layer); err != nil {
			return target, err
		}
	}
	_, err := imageConfig(ctx, store, target, expected)
	return target, err
}

func imageConfig(ctx context.Context, store content.Provider, target oci.Descriptor, expected imageIdentity) (oci.Image, error) {
	var config oci.Image
	var manifest oci.Manifest
	data, err := content.ReadBlob(ctx, store, target)
	if err != nil || digest.FromBytes(data).String() != expected.Manifest || json.Unmarshal(data, &manifest) != nil {
		return config, badImage
	}
	data, err = content.ReadBlob(ctx, store, manifest.Config)
	if err != nil || digest.FromBytes(data) != manifest.Config.Digest || json.Unmarshal(data, &config) != nil {
		return config, badImage
	}
	if config.OS != "linux" || config.Architecture != "arm64" || config.RootFS.Type != "layers" || len(config.RootFS.DiffIDs) != len(expected.Layers) ||
		config.Config.User != "sandbox" || len(config.Config.Entrypoint) > 0 || len(config.Config.Cmd) == 0 || !slices.Equal(config.Config.Cmd, expected.Command) {
		return config, badImage
	}
	for i, diff := range config.RootFS.DiffIDs {
		if !validDigest(expected.Layers[i]) || diff.String() != expected.Layers[i] {
			return config, badImage
		}
	}
	return config, nil
}
