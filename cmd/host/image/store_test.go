package image

import (
	"errors"
	"os"
	"testing"

	"github.com/opencontainers/image-spec/specs-go"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func seeded(t *testing.T) (string, *export, oci.Index) {
	t.Helper()
	root := temp(t)
	dir := root + "/images/store"
	f := fixture(t, dir, "base")
	m := f.finish(t)
	m.Platform = &f.config.Platform
	m.Annotations = map[string]string{oci.AnnotationRefName: "builtin/ubuntu", "sbx.input.digest": string(sum([]byte("test input")))}
	idx := oci.Index{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageIndex, Manifests: []oci.Descriptor{m}}
	write(t, dir+"/index.json", string(encoded(t, idx)))
	write(t, dir+"/oci-layout", `{"imageLayoutVersion":"1.0.0"}`)
	return root, f, idx
}

func TestStoreRootReplacement(t *testing.T) {
	root := temp(t) + "/private"
	check(t, os.Mkdir(root, 0700))
	s, err := Open(root)
	check(t, err)
	in := stage(t, s, global(t, root, "dev", "FROM ubuntu"))
	id := output(t, in, "approved")
	check(t, os.Rename(root, root+"-previous"))
	check(t, os.Mkdir(root, 0700))
	if err := in.Publish(t.Context(), id); err == nil {
		t.Fatal("published into a different storage root")
	}
	absent(t, root+"/images")
}

func TestStoreRead(t *testing.T) {
	root, f, idx := seeded(t)
	s, err := Open(root)
	check(t, err)
	rows, err := s.List(t.Context())
	check(t, err)
	if len(rows) != 1 || rows[0].Reference != "builtin/ubuntu" || rows[0].Manifest.Digest != idx.Manifests[0].Digest {
		t.Fatal(rows)
	}
	if _, err := s.Pin(t.Context(), "global/missing"); !errors.Is(err, os.ErrNotExist) {
		t.Errorf("missing reference: %v", err)
	}
	p, err := s.Pin(t.Context(), "builtin/ubuntu")
	check(t, err)
	path, err := p.LayerPath(0)
	check(t, err)
	if path != blob(f.dir, f.manifest.Layers[0].Digest) {
		t.Fatal(path)
	}
	if _, err := p.LayerPath(1); err == nil {
		t.Fatal("accepted extra layer")
	}
	check(t, p.Close())
	if _, err := p.LayerPath(0); err == nil {
		t.Fatal("read released pin")
	}
	write(t, path, "bad layer")
	if _, err := s.Pin(t.Context(), "builtin/ubuntu"); err == nil {
		t.Fatal("pinned corrupt layer")
	}
}

func TestStoreReadRejectsInvalidState(t *testing.T) {
	for _, kind := range []string{"duplicate", "bad name", "wrong platform", "bad input", "invalid index", "exposed store", "symlink", "layout", "unlisted layout"} {
		t.Run(kind, func(t *testing.T) {
			root, f, idx := seeded(t)
			d := idx.Manifests[0]
			switch kind {
			case "duplicate":
				idx.Manifests = append(idx.Manifests, d)
			case "bad name":
				d.Annotations[oci.AnnotationRefName] = "global/../dev"
			case "wrong platform":
				d.Platform.Architecture = "386"
			case "bad input":
				d.Annotations["sbx.input.digest"] = "invalid"
			case "invalid index":
				idx.SchemaVersion = 1
			case "exposed store":
				check(t, os.Chmod(f.dir, 0755))
			case "symlink":
				check(t, os.Rename(f.dir, f.dir+"-other"))
				check(t, os.Symlink(f.dir+"-other", f.dir))
			case "layout":
				write(t, f.dir+"/oci-layout", "{}")
			case "unlisted layout":
				check(t, os.Remove(f.dir+"/oci-layout"))
			}
			write(t, f.dir+"/index.json", string(encoded(t, idx)))
			s, err := Open(root)
			if err == nil {
				_, err = s.List(t.Context())
			}
			if err == nil {
				t.Fatal("invalid store accepted")
			}
		})
	}
}
