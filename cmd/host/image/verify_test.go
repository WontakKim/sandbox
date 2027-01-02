package image

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/klauspost/compress/zstd"
	"github.com/opencontainers/go-digest"
	"github.com/opencontainers/image-spec/specs-go"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func sum(data []byte) digest.Digest {
	// The test binary must not register SHA-256 on behalf of the Host.
	h := crypto.SHA256.New()
	h.Write(data)
	return digest.Digest(fmt.Sprintf("sha256:%x", h.Sum(nil)))
}
func blob(dir string, id digest.Digest) string {
	return filepath.Join(dir, "blobs", "sha256", strings.TrimPrefix(string(id), "sha256:"))
}
func put(t *testing.T, dir, media string, data []byte) oci.Descriptor {
	t.Helper()
	id := sum(data)
	write(t, blob(dir, id), string(data))
	return oci.Descriptor{Digest: id, Size: int64(len(data)), MediaType: media}
}
func encoded(t *testing.T, v any) []byte {
	t.Helper()
	b, err := json.Marshal(v)
	check(t, err)
	return b
}

// Construct an independent export, including the hashes of the *uncompressed* tar streams.
type export struct {
	dir      string
	manifest oci.Manifest
	config   oci.Image
}

func fixture(t *testing.T, dir string, layers ...string) *export {
	t.Helper()
	f := &export{
		dir:      dir,
		manifest: oci.Manifest{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageManifest},
		config: oci.Image{
			Platform: oci.Platform{OS: "linux", Architecture: "arm64"},
			Config: oci.ImageConfig{
				User: "sandbox", Cmd: []string{"/bin/bash"},
				Env: []string{"HOME=/home/sandbox", "PATH=/usr/local/bin:/usr/bin:/bin"},
			},
			RootFS: oci.RootFS{Type: "layers"},
		},
	}
	for i, value := range layers {
		var plain, packed bytes.Buffer
		tw := tar.NewWriter(&plain)
		check(t, tw.WriteHeader(&tar.Header{Name: "fixture", Mode: 0644, Size: int64(len(value))}))
		_, err := tw.Write([]byte(value))
		check(t, err)
		check(t, tw.Close())
		f.config.RootFS.DiffIDs = append(f.config.RootFS.DiffIDs, sum(plain.Bytes()))
		media := oci.MediaTypeImageLayer
		switch i % 3 {
		case 0:
			media = oci.MediaTypeImageLayerGzip
			w := gzip.NewWriter(&packed)
			_, err = w.Write(plain.Bytes())
			check(t, err)
			check(t, w.Close())
		case 1:
			packed.Write(plain.Bytes())
		case 2:
			media = oci.MediaTypeImageLayerZstd
			w, err := zstd.NewWriter(&packed)
			check(t, err)
			_, err = w.Write(plain.Bytes())
			check(t, err)
			check(t, w.Close())
		}
		f.manifest.Layers = append(f.manifest.Layers, put(t, dir, media, packed.Bytes()))
	}
	return f
}
func (f *export) finish(t *testing.T) oci.Descriptor {
	t.Helper()
	f.manifest.Config = put(t, f.dir, oci.MediaTypeImageConfig, encoded(t, f.config))
	return f.putManifest(t)
}
func (f *export) putManifest(t *testing.T) oci.Descriptor {
	return put(t, f.dir, oci.MediaTypeImageManifest, encoded(t, f.manifest))
}
func (f *export) index(t *testing.T, entries ...oci.Descriptor) digest.Digest {
	t.Helper()
	idx := oci.Index{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageIndex, Manifests: entries}
	return put(t, f.dir, idx.MediaType, encoded(t, idx)).Digest
}

func TestVerifySelectedManifest(t *testing.T) {
	f := fixture(t, temp(t), "a", "b", "c")
	f.config.Config.Cmd = []string{"/usr/bin/tool", "--version"}
	m := f.finish(t)
	m.Platform = &oci.Platform{OS: "linux", Architecture: "arm64", Variant: "v8"}
	other := m
	other.Platform = &oci.Platform{OS: "linux", Architecture: "amd64"}
	other.Digest = sum([]byte("not provided"))
	for _, id := range []digest.Digest{m.Digest, f.index(t, other, m)} {
		image, err := verifyOutput(t.Context(), f.dir, id)
		check(t, err)
		if image.Manifest.Digest != m.Digest || !slices.Equal(image.Config.Config.Cmd, f.config.Config.Cmd) || !slices.Equal(image.Config.RootFS.DiffIDs, f.config.RootFS.DiffIDs) {
			t.Fatalf("selected wrong image: %+v", image)
		}
		want := m.Size + f.manifest.Config.Size
		for _, l := range f.manifest.Layers {
			want += l.Size
		}
		if image.PackedSize != want {
			t.Errorf("packed size %d, want %d", image.PackedSize, want)
		}
	}
	for _, id := range []digest.Digest{f.index(t, other), f.index(t, m, m), f.index(t, oci.Descriptor{Digest: m.Digest, Size: m.Size + 1, MediaType: m.MediaType, Platform: m.Platform}), "sha256:../../outside", sum(nil)} {
		if _, err := verifyOutput(t.Context(), f.dir, id); err == nil {
			t.Errorf("accepted invalid root %q", id)
		}
	}
}

func TestVerifyConfig(t *testing.T) {
	for name, change := range map[string]func(*oci.Image){
		"architecture":   func(i *oci.Image) { i.Architecture = "amd64" },
		"os":             func(i *oci.Image) { i.OS = "windows" },
		"variant":        func(i *oci.Image) { i.Variant = "v7" },
		"user":           func(i *oci.Image) { i.Config.User = "root" },
		"entrypoint":     func(i *oci.Image) { i.Config.Entrypoint = []string{"sh"} },
		"empty":          func(i *oci.Image) { i.Config.Cmd = nil },
		"executable":     func(i *oci.Image) { i.Config.Cmd = []string{"/workspace/run"} },
		"relative":       func(i *oci.Image) { i.Config.Cmd = []string{"bin/run"} },
		"argument":       func(i *oci.Image) { i.Config.Cmd = []string{"sh", "x y"} },
		"home":           func(i *oci.Image) { i.Config.Env[0] = "HOME=/root" },
		"duplicate path": func(i *oci.Image) { i.Config.Env = append(i.Config.Env, "PATH=/bin") },
		"workspace path": func(i *oci.Image) { i.Config.Env[1] = "PATH=/bin:/workspace" },
		"relative path":  func(i *oci.Image) { i.Config.Env[1] = "PATH=bin" },
		"traversal":      func(i *oci.Image) { i.Config.Env[1] = "PATH=/opt/../workspace" },
		"nul":            func(i *oci.Image) { i.Config.Env = append(i.Config.Env, "A=X\x00") },
		"rootfs":         func(i *oci.Image) { i.RootFS.Type = "missing" },
		"count":          func(i *oci.Image) { i.RootFS.DiffIDs = i.RootFS.DiffIDs[:1] },
		"order":          func(i *oci.Image) { slices.Reverse(i.RootFS.DiffIDs) },
	} {
		t.Run(name, func(t *testing.T) {
			f := fixture(t, temp(t), "a", "b")
			change(&f.config)
			if _, err := verifyOutput(t.Context(), f.dir, f.finish(t).Digest); err == nil {
				t.Fatalf("accepted %s", name)
			}
		})
	}
}

func TestVerifyDescriptors(t *testing.T) {
	for _, kind := range []string{"manifest", "config", "layer"} {
		for _, bad := range []string{"size", "hash", "missing", "symlink", "hardlink", "urls", "media"} {
			t.Run(kind+"/"+bad, func(t *testing.T) {
				f := fixture(t, temp(t), "a")
				if bad == "hash" {
					f.manifest.Annotations = map[string]string{"note": "old"}
					f.config.Author = "old"
				}
				manifest := f.finish(t)
				verify := func() error {
					if kind != "manifest" {
						manifest = f.putManifest(t)
					}
					manifest.Platform = &f.config.Platform
					_, err := verifyOutput(t.Context(), f.dir, f.index(t, manifest))
					return err
				}
				d := map[string]*oci.Descriptor{"manifest": &manifest, "config": &f.manifest.Config, "layer": &f.manifest.Layers[0]}[kind]
				p := blob(f.dir, d.Digest)
				switch bad {
				case "size":
					d.Size++
				case "hash":
					check(t, verify())
					data := load(t, p)
					if kind == "layer" {
						data[4] ^= 1 // Change only gzip MTIME; the tar stream and DiffID stay identical.
					} else {
						data = bytes.Replace(data, []byte(`"old"`), []byte(`"new"`), 1)
					}
					changed := put(t, f.dir, d.MediaType, data)
					if changed.Size != d.Size || changed.Digest == d.Digest {
						t.Fatal("expected different content of the same size")
					}
					original := d.Digest
					d.Digest = changed.Digest
					check(t, verify())
					d.Digest = original
					check(t, os.Rename(blob(f.dir, changed.Digest), p))
				case "missing":
					check(t, os.Remove(p))
				case "symlink":
					check(t, os.Rename(p, p+".other"))
					check(t, os.Symlink(p+".other", p))
				case "hardlink":
					check(t, os.Link(p, p+".other"))
				case "urls":
					d.URLs = []string{"https://example.invalid/blob"}
				case "media":
					d.MediaType = "text/plain"
				}
				if verify() == nil {
					t.Fatal("accepted invalid descriptor")
				}
			})
		}
	}
}
