package image

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func stage(t *testing.T, s *Store, d *Definition) *Inputs {
	t.Helper()
	b, err := s.Select(t.Context(), d)
	check(t, err)
	t.Cleanup(func() { check(t, b.Close()) })
	in, err := b.Stage(temp(t), nil)
	check(t, err)
	return in
}
func load(t *testing.T, path string) []byte {
	t.Helper()
	data, err := os.ReadFile(path)
	check(t, err)
	return data
}
func output(t *testing.T, in *Inputs, values ...string) digest.Digest {
	t.Helper()
	f := fixture(t, in.outputDir, values...)
	return f.finish(t).Digest
}
func publish(t *testing.T, s *Store, d *Definition, values ...string) digest.Digest {
	t.Helper()
	in := stage(t, s, d)
	id := output(t, in, values...)
	check(t, in.Publish(t.Context(), id))
	check(t, in.build.Close())
	return id
}

func TestPublishAndReuse(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	d, err := Builtin("ubuntu")
	check(t, err)
	in := stage(t, s, d)
	// Export through the same local store interface as the builder, not the Host store.
	f := fixture(t, temp(t), "base")
	m := f.finish(t)
	m.Platform = &f.config.Platform
	index := f.index(t, m)
	for _, id := range []digest.Digest{index, m.Digest, f.manifest.Config.Digest, f.manifest.Layers[0].Digest, sum([]byte("unselected"))} {
		data := []byte("unselected")
		if id != sum(data) {
			data = load(t, blob(f.dir, id))
		}
		check(t, content.WriteBlob(t.Context(), in.Output, id.String(), bytes.NewReader(data), oci.Descriptor{Digest: id, Size: int64(len(data))}))
	}
	check(t, in.Publish(t.Context(), index))
	check(t, in.build.Close())
	dir := root + "/images/store"
	var layout oci.ImageLayout
	check(t, json.Unmarshal(load(t, dir+"/oci-layout"), &layout))
	if layout.Version != "1.0.0" {
		t.Fatal(layout)
	}
	var idx oci.Index
	check(t, json.Unmarshal(load(t, dir+"/index.json"), &idx))
	if idx.SchemaVersion != 2 || len(idx.Manifests) != 1 || idx.Manifests[0].Digest != m.Digest || idx.Manifests[0].Annotations[oci.AnnotationRefName] != "builtin/ubuntu" {
		t.Fatal(idx)
	}
	entries, err := os.ReadDir(dir + "/blobs/sha256")
	check(t, err)
	if len(entries) != 3 {
		t.Fatal("expected selected manifest, config and layer only", entries)
	}
	again, err := s.Select(t.Context(), d)
	check(t, err)
	defer again.Close()
	if again.Current == nil || again.Current.Manifest.Digest != m.Digest || again.Current.InputDigest != d.InputDigest("") {
		t.Fatal("published image not reusable")
	}
	old := stat(t, dir+"/index.json")
	replace, err := again.Stage(temp(t), nil)
	check(t, err)
	newID := output(t, replace, "rebuild")
	check(t, replace.Publish(t.Context(), newID))
	if os.SameFile(old, stat(t, dir+"/index.json")) {
		t.Fatal("index overwritten in place")
	}
	pin, err := s.Pin(t.Context(), d.Reference())
	check(t, err)
	defer pin.Close()
	if pin.Manifest.Digest != newID {
		t.Fatal("forced build not published")
	}
}

func TestPublishRejectsUnapprovedResults(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	base, err := Builtin("ubuntu")
	check(t, err)
	publish(t, s, base, "approved")
	child := global(t, root, "dev", "FROM sbx/ubuntu:latest\n")
	publish(t, s, child, "approved", "child")
	index := root + "/images/store/index.json"
	before := load(t, index)
	for _, kind := range []string{"uncaptured command", "bad inherited command", "wrong parent layers", "missing export layer", "wrong digest", "closed selection", "cancelled", "symlinked output"} {
		t.Run(kind, func(t *testing.T) {
			def := child
			if kind == "uncaptured command" {
				def = global(t, root, "dev", "FROM sbx/ubuntu:latest\nCMD [\"java\"]")
			}
			in := stage(t, s, def)
			f := fixture(t, temp(t), "approved", "extra")
			if kind == "bad inherited command" {
				f.config.Config.Cmd = []string{"unapproved"}
			}
			if kind == "wrong parent layers" {
				f = fixture(t, temp(t), "different", "extra")
			}
			m := f.finish(t)
			for _, d := range append([]oci.Descriptor{m, f.manifest.Config}, f.manifest.Layers...) {
				target := blob(in.outputDir, d.Digest)
				if _, err := os.Lstat(target); errors.Is(err, os.ErrNotExist) {
					write(t, target, string(load(t, blob(f.dir, d.Digest))))
				}
			}
			ctx := t.Context()
			switch kind {
			case "missing export layer":
				check(t, os.Remove(blob(in.outputDir, f.manifest.Layers[0].Digest)))
			case "wrong digest":
				m.Digest = sum([]byte("not present"))
			case "closed selection":
				check(t, in.build.Close())
			case "cancelled":
				cancelled, cancel := context.WithCancel(ctx)
				cancel()
				ctx = cancelled
			case "symlinked output":
				check(t, os.Rename(in.outputDir, in.outputDir+"-link"))
				check(t, os.Symlink(in.outputDir+"-link", in.outputDir))
			}
			if err := in.Publish(ctx, m.Digest); err == nil {
				t.Fatal("published invalid output")
			}
			if !bytes.Equal(before, load(t, index)) {
				t.Fatal("modified previous index")
			}
		})
	}
}

func TestPublishParentTargetRaces(t *testing.T) {
	for _, change := range []string{"target", "parent", "target inputs only", "parent inputs only"} {
		t.Run(change, func(t *testing.T) {
			root := temp(t)
			s, err := Open(root)
			check(t, err)
			parent := global(t, root, "base", "FROM ubuntu")
			parentID := publish(t, s, parent, "base")
			child := global(t, root, "dev", "FROM sbx/base:latest")
			childID := publish(t, s, child, "base", "child")
			in := stage(t, s, child)
			id := output(t, in, "base", "updated")
			value := "different"
			if strings.Contains(change, "inputs only") {
				value = "base"
			}
			if strings.HasPrefix(change, "parent") {
				newParent := global(t, root, "base", "FROM ubuntu\n# changed")
				got := publish(t, s, newParent, value)
				if value == "base" && got != parentID {
					t.Fatal("fixture changed parent manifest")
				}
			} else {
				newTarget := global(t, root, "dev", "FROM sbx/base:latest\n# changed")
				if value == "base" {
					value = "child"
				}
				got := publish(t, s, newTarget, "base", value)
				if value == "child" && got != childID {
					t.Fatal("fixture changed target manifest")
				}
			}
			before := load(t, s.dir+"/index.json")
			if err := in.Publish(t.Context(), id); err == nil {
				t.Fatal("published stale selection")
			}
			if !bytes.Equal(before, load(t, s.dir+"/index.json")) {
				t.Fatal("lost newer update")
			}
		})
	}
}

func TestPublishInheritedCommand(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	parent := global(t, root, "base", "FROM alpine\nCMD [\"ruby\",\"--version\"]")
	in := stage(t, s, parent)
	f := fixture(t, in.outputDir, "base")
	args := []string{"ruby", "--version"}
	f.config.Config.Cmd = args
	m := f.finish(t)
	check(t, in.Publish(t.Context(), m.Digest))
	child := global(t, root, "dev", "FROM sbx/base:latest")
	next := stage(t, s, child)
	g := fixture(t, next.outputDir, "base", "child")
	g.config.Config.Cmd = args
	check(t, next.Publish(t.Context(), g.finish(t).Digest))
	p, err := s.Pin(t.Context(), child.Reference())
	check(t, err)
	defer p.Close()
	if p.Parent != "global/base" || p.ParentDigest != m.Digest || !slices.Equal(p.Config.Config.Cmd, args) {
		t.Fatal("lost approved parent metadata")
	}
}
