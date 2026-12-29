package main

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"testing"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func TestLocalManifest(t *testing.T) {
	ctx := context.Background()
	layer := []byte("payload")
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
	if err != nil || got.Digest != md.Digest {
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
