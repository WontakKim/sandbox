package image

import (
	"bytes"
	"os"
	"strings"
	"testing"

	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func TestAmbiguousIndex(t *testing.T) {
	for _, extra := range []string{`,"manifests":[]`, `,"Manifests":[]`, `,"manife\u0073ts":[]`, `,"manife\u017fts":[]`, `,"schemaVersion":2`, `,"unknown":true`} {
		t.Run(extra, func(t *testing.T) {
			root, f, idx := seeded(t)
			s, err := Open(root)
			check(t, err)
			in := stage(t, s, global(t, root, "dev", "FROM alpine"))
			id := output(t, in, "other")
			bad := strings.TrimSuffix(string(encoded(t, idx)), "}") + extra + "}"
			write(t, f.dir+"/index.json", bad)
			if _, err := s.List(t.Context()); err == nil {
				t.Error("reported ambiguous index as valid")
			}
			if err := in.Publish(t.Context(), id); err == nil {
				t.Error("accepted publication on uncertain graph")
			}
			if string(load(t, f.dir+"/index.json")) != bad {
				t.Error("rewrote ambiguous index")
			}
			if _, err := os.Stat(blob(f.dir, idx.Manifests[0].Digest)); err != nil {
				t.Error("lost hidden manifest", err)
			}
		})
	}
}

func TestUntrustedExportMetadata(t *testing.T) {
	for _, kind := range []string{"duplicate config member", "inline cache", "duplicate manifest member", "nested duplicate ref"} {
		t.Run(kind, func(t *testing.T) {
			f := fixture(t, temp(t), "first")
			m := f.finish(t)
			switch kind {
			case "duplicate config member", "inline cache":
				field := `"architecture":"amd64",`
				if kind == "inline cache" {
					field = `"moby.buildkit.cache.v0":"YQ==",`
				}
				f.manifest.Config = put(t, f.dir, oci.MediaTypeImageConfig, append([]byte("{"+field), encoded(t, f.config)[1:]...))
				m = f.putManifest(t)
			case "duplicate manifest member":
				m = put(t, f.dir, m.MediaType, append([]byte(`{"layers":[],`), encoded(t, f.manifest)[1:]...))
			case "nested duplicate ref":
				root, g, idx := seeded(t)
				s, err := Open(root)
				check(t, err)
				name := `"org.opencontainers.image.ref.name"`
				data := bytes.Replace(encoded(t, idx), []byte(name), []byte(name+`:"global/dev",`+name), 1)
				write(t, g.dir+"/index.json", string(data))
				if _, err := s.List(t.Context()); err == nil {
					t.Fatal("ambiguous annotation accepted")
				}
				return
			}
			if _, err := verifyOutput(t.Context(), f.dir, m.Digest); err == nil {
				t.Fatal("unsafe metadata accepted")
			}
		})
	}
}

func TestCorruptExistingBlob(t *testing.T) {
	root, f, _ := seeded(t)
	s, err := Open(root)
	check(t, err)
	in := stage(t, s, global(t, root, "dev", "FROM alpine"))
	id := output(t, in, "base")
	before := load(t, f.dir+"/index.json")
	layer := f.manifest.Layers[0]
	write(t, blob(f.dir, layer.Digest), strings.Repeat("x", int(layer.Size)))
	if err := in.Publish(t.Context(), id); err == nil {
		t.Fatal("reused damaged blob")
	}
	if !bytes.Equal(load(t, f.dir+"/index.json"), before) {
		t.Fatal("modified prior index")
	}
}
