package main

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"testing"

	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/core/images"
	"github.com/containerd/containerd/v2/core/snapshots"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/containerd/errdefs"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func testManifest(t *testing.T, layer []byte) (imageIdentity, oci.Descriptor, func([]byte) *bytes.Reader) {
	t.Helper()
	descriptor := func(media string, b []byte) oci.Descriptor {
		return oci.Descriptor{MediaType: media, Digest: digest.FromBytes(b), Size: int64(len(b))}
	}
	layerDesc := descriptor(oci.MediaTypeImageLayer, layer)
	cfg := oci.Image{Platform: oci.Platform{OS: "linux", Architecture: "arm64"}, Config: oci.ImageConfig{User: "sandbox", Env: []string{"HOME=/home/sandbox", "PATH=/usr/bin"}, Cmd: []string{"example"}}, RootFS: oci.RootFS{Type: "layers", DiffIDs: []digest.Digest{layerDesc.Digest}}}
	config, _ := json.Marshal(cfg)
	m := oci.Manifest{MediaType: oci.MediaTypeImageManifest, Config: descriptor(oci.MediaTypeImageConfig, config), Layers: []oci.Descriptor{layerDesc}}
	m.SchemaVersion = 2
	manifest, _ := json.Marshal(m)
	md := descriptor(m.MediaType, manifest)
	identity := imageIdentity{Index: digest.FromString("index").String(), Manifest: md.Digest.String(), Command: cfg.Config.Cmd, Layers: []string{layerDesc.Digest.String()}}
	archive := func(b []byte) *bytes.Reader {
		buf := new(bytes.Buffer)
		w := tar.NewWriter(buf)
		for _, entry := range []struct {
			d    oci.Descriptor
			data []byte
		}{{layerDesc, b}, {md, manifest}, {m.Config, config}} {
			if err := w.WriteHeader(&tar.Header{Name: "blobs/sha256/" + entry.d.Digest.Encoded(), Size: entry.d.Size}); err != nil {
				t.Fatal(err)
			}
			if _, err := w.Write(entry.data); err != nil {
				t.Fatal(err)
			}
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		return bytes.NewReader(buf.Bytes())
	}
	return identity, layerDesc, archive
}

func TestLocalManifest(t *testing.T) {
	ctx := context.Background()
	layer := []byte("payload")
	identity, layerDesc, archive := testManifest(t, layer)
	store, err := local.NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := importManifest(ctx, store, archive([]byte("changed")), identity); err == nil {
		t.Fatal("accepted corrupt blob")
	}
	wrong := identity
	wrong.Layers = []string{digest.FromString("other").String()}
	if _, err := importManifest(ctx, store, archive(layer), wrong); err == nil {
		t.Fatal("accepted wrong diff id")
	}
	got, err := importManifest(ctx, store, archive(layer), identity)
	if err != nil || got.Digest.String() != identity.Manifest {
		t.Fatal(got, err)
	}
	read, err := content.ReadBlob(ctx, store, layerDesc)
	if err != nil || !bytes.Equal(read, layer) {
		t.Fatal("missing verified layer", err)
	}
	if _, err := importManifest(ctx, store, archive([]byte("changed")), identity); err == nil {
		t.Fatal("cache shadowed corruption")
	}
}

// The local content store verifies bytes but has no containerd GC metadata.
type testContent struct{ content.Store }

func (s testContent) Update(_ context.Context, info content.Info, _ ...string) (content.Info, error) {
	return info, nil
}

type testImages struct {
	images.Store
	blobs     content.Store
	records   map[string]oci.Descriptor
	snapshots fakeSnapshots
	unpacks   int
	commit    string
}

func newTestImages(t *testing.T) *testImages {
	t.Helper()
	store, err := local.NewStore(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return &testImages{blobs: testContent{store}, records: map[string]oci.Descriptor{}, snapshots: fakeSnapshots{data: map[string]snapshots.Info{}}}
}

func (s *testImages) ContentStore() content.Store { return s.blobs }
func (s *testImages) ImageService() images.Store  { return s }
func (s *testImages) SnapshotService(name string) snapshots.Snapshotter {
	if name != "overlayfs" {
		return nil
	}
	return s.snapshots
}
func (s *testImages) Create(_ context.Context, image images.Image) (images.Image, error) {
	s.records[image.Name] = image.Target
	return image, nil
}
func (s *testImages) GetImage(_ context.Context, name string) (client.Image, error) {
	target, ok := s.records[name]
	if !ok {
		return nil, errdefs.ErrNotFound
	}
	return testImage{store: s, target: target}, nil
}

type testImage struct {
	client.Image
	store  *testImages
	target oci.Descriptor
}

func (i testImage) Target() oci.Descriptor { return i.target }
func (i testImage) Unpack(_ context.Context, name string, _ ...client.UnpackOpt) error {
	if name != "overlayfs" {
		return errdefs.ErrNotFound
	}
	i.store.unpacks++
	if key := i.store.commit; key != "" {
		i.store.snapshots.data[key] = snapshots.Info{Name: key, Kind: snapshots.KindCommitted}
	}
	return nil
}

func writeArchive(t *testing.T, archive io.Reader) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "image.tar")
	data, err := io.ReadAll(archive)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestPrepareImageFailures(t *testing.T) {
	layer := []byte("payload")
	id, desc, archive := testManifest(t, layer)
	for _, scenario := range []string{"occupied before", "occupied after", "corrupt", "missing parent"} {
		t.Run(scenario, func(t *testing.T) {
			store := newTestImages(t)
			if scenario != "missing parent" {
				store.commit = desc.Digest.String()
			}
			data := layer
			if scenario == "corrupt" {
				data = []byte("changed")
			}
			checkEmpty := func(context.Context) error {
				if scenario == "occupied before" || scenario == "occupied after" && store.unpacks > 0 {
					return conflict
				}
				return nil
			}
			if _, err := prepareImage(t.Context(), store, writeArchive(t, archive(data)), id, checkEmpty); err == nil {
				t.Fatal("reported ready despite preparation failure")
			}
			if (scenario == "occupied before" || scenario == "corrupt") && (len(store.records) != 0 || store.unpacks > 0) {
				t.Fatal("published or unpacked an unadmitted image")
			}
		})
	}
}

func TestImageSlots(t *testing.T) {
	ctx := t.Context()
	layer := []byte("payload")
	id, desc, archive := testManifest(t, layer)
	store := newTestImages(t)
	store.commit = desc.Digest.String()
	path := writeArchive(t, archive(layer))
	if _, err := prepareImage(ctx, store, path, id, func(context.Context) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	unpacks := store.unpacks
	r := request{Action: "ensure", Create: true, Prepared: true, Identity: id}
	for _, slot := range []string{instance, processID} {
		r.Slot = slot
		image, record, err := loadSlot(ctx, store, path, r)
		if err != nil || image.Target().Digest.String() != id.Manifest || record.Slot != slot || record.Parent != desc.Digest.String() {
			t.Fatalf("prepared slot %s: %v, %v", slot, record, err)
		}
	}
	if _, _, err := loadSlot(ctx, store, path, r); err == nil {
		t.Fatal("reused a writable slot")
	}
	if store.unpacks != unpacks {
		t.Fatal("unpacked an already prepared image")
	}

	late := []byte("another image")
	lateID, lateDesc, lateArchive := testManifest(t, late)
	store.commit = lateDesc.Digest.String()
	r.Slot, r.Identity, r.Prepared = generation, lateID, false
	if _, slot, err := loadSlot(ctx, store, writeArchive(t, lateArchive(late)), r); err != nil || slot.Parent != lateDesc.Digest.String() {
		t.Fatalf("late archive slot: %v, %v", slot, err)
	}
	for _, slot := range []string{instance, processID} {
		info := store.snapshots.data["slot-"+slot]
		if info.Kind != snapshots.KindActive || info.Parent != desc.Digest.String() {
			t.Fatalf("lost original slot %s", slot)
		}
	}
}

func TestPreparedImageMismatch(t *testing.T) {
	ctx := t.Context()
	layer := []byte("payload")
	id, desc, archive := testManifest(t, layer)
	store := newTestImages(t)
	store.commit = desc.Digest.String()
	path := writeArchive(t, archive(layer))
	if _, err := prepareImage(ctx, store, path, id, func(context.Context) error { return nil }); err != nil {
		t.Fatal(err)
	}
	other := digest.FromString("other").String()
	unpacks := store.unpacks
	for _, mismatch := range []string{"index", "manifest", "command", "layers", "parent"} {
		r := request{Action: "ensure", Slot: instance, Create: true, Prepared: true, Identity: id}
		switch mismatch {
		case "index":
			r.Identity.Index = other
		case "manifest":
			r.Identity.Manifest = other
		case "command":
			r.Identity.Command = []string{"other"}
		case "layers":
			r.Identity.Layers = []string{other}
			store.snapshots.data[other] = snapshots.Info{Name: other, Kind: snapshots.KindCommitted}
		case "parent":
			delete(store.snapshots.data, desc.Digest.String())
		}
		if _, _, err := loadSlot(ctx, store, path, r); err == nil || store.unpacks != unpacks {
			t.Fatalf("accepted or tried to repair %s mismatch", mismatch)
		}
		if _, ok := store.snapshots.data["slot-"+instance]; ok {
			t.Fatalf("allocated a writable slot despite %s mismatch", mismatch)
		}
	}
}

func TestPreparedImageResolvedManifest(t *testing.T) {
	ctx := t.Context()
	layer := []byte("payload")
	id, desc, archive := testManifest(t, layer)
	store := newTestImages(t)
	store.commit = desc.Digest.String()
	path := writeArchive(t, archive(layer))
	if _, err := prepareImage(ctx, store, path, id, func(context.Context) error { return nil }); err != nil {
		t.Fatal(err)
	}

	// Trailing JSON whitespace changes the manifest digest but not the config or layers.
	target := store.records[id.imageName()]
	manifest, err := content.ReadBlob(ctx, store.blobs, target)
	if err != nil {
		t.Fatal(err)
	}
	manifest = append(manifest, '\n')
	target.Digest = digest.FromBytes(manifest)
	target.Size = int64(len(manifest))
	if err := content.WriteBlob(ctx, store.blobs, "alternate", bytes.NewReader(manifest), target); err != nil {
		t.Fatal(err)
	}
	store.records[id.imageName()] = target

	unpacks := store.unpacks
	r := request{Action: "ensure", Slot: instance, Create: true, Prepared: true, Identity: id}
	if _, _, err := loadSlot(ctx, store, path, r); err == nil || store.unpacks != unpacks {
		t.Fatal("accepted or tried to repair a different manifest under the requested image key")
	}
	if _, ok := store.snapshots.data["slot-"+instance]; ok {
		t.Fatal("allocated a writable slot despite a resolved manifest mismatch")
	}

	r.Identity.Manifest = target.Digest.String()
	store.records[r.Identity.imageName()] = target
	if _, _, err := loadSlot(ctx, store, path, r); err != nil {
		t.Fatalf("rejected the same manifest under its matching key: %v", err)
	}
}

func TestPrepareImage(t *testing.T) {
	layer := []byte("payload")
	id, desc, archive := testManifest(t, layer)
	path := writeArchive(t, archive(layer))
	store := newTestImages(t)
	store.commit = desc.Digest.String()
	var before, after bool
	checkEmpty := func(context.Context) error {
		if len(store.records) == 0 {
			before = true
		}
		if store.unpacks > 0 {
			after = true
		}
		return nil
	}
	parent, err := prepareImage(t.Context(), store, path, id, checkEmpty)
	if err != nil || parent != desc.Digest.String() || !before || !after {
		t.Fatalf("parent %s, checked before=%v after=%v: %v", parent, before, after, err)
	}
	if len(store.snapshots.data) != 1 || store.snapshots.data[parent].Kind != snapshots.KindCommitted {
		t.Fatal("expected only a committed image layer")
	}
}
