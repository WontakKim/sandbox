package image

import (
	"encoding/json"
	"os"
	"testing"

	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func TestSelectRechecksApprovedInputs(t *testing.T) {
	for _, kind := range []string{"command", "parent digest", "parent order", "corrupt previous"} {
		t.Run(kind, func(t *testing.T) {
			root := temp(t)
			s, err := Open(root)
			check(t, err)
			base := global(t, root, "base", "FROM ubuntu")
			parentID := publish(t, s, base, "one", "two")
			child := global(t, root, "dev", "FROM sbx/base:latest\nCMD [\"/bin/bash\"]")
			publish(t, s, child, "one", "two", "three")
			f := fixture(t, s.dir, "other")
			m := f.finish(t)
			path := s.dir + "/index.json"
			var idx oci.Index
			check(t, json.Unmarshal(load(t, path), &idx))
			for i, d := range idx.Manifests {
				if d.Annotations[oci.AnnotationRefName] != "global/dev" {
					continue
				}
				switch kind {
				case "command":
					child = global(t, root, "dev", "FROM sbx/base:latest\nCMD [\"java\"]")
					d.Annotations["sbx.input.digest"] = string(child.InputDigest(parentID))
				case "parent digest":
					d.Annotations["sbx.parent.digest"] = string(sum([]byte("different")))
				case "parent order":
					idx.Manifests[i].Digest = m.Digest
					idx.Manifests[i].Size = m.Size
				case "corrupt previous":
					check(t, os.Remove(blob(s.dir, d.Digest)))
					child = global(t, root, "dev", "FROM sbx/base:latest\n# changed")
				}
			}
			write(t, path, string(encoded(t, idx)))
			if b, err := s.Select(t.Context(), child); err == nil {
				b.Close()
				t.Fatal("selected or authorized replacement of unverifiable image")
			}
		})
	}
}

func TestSelectChangedInputsRequireBuild(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	base := global(t, root, "base", "FROM ubuntu")
	publish(t, s, base, "one")
	child := global(t, root, "dev", "FROM sbx/base:latest")
	publish(t, s, child, "one", "two")
	b, err := s.Select(t.Context(), child)
	check(t, err)
	defer b.Close()
	if b.Current == nil {
		t.Fatal("unchanged parent did not reuse")
	}
	publish(t, s, base, "changed")
	next, err := s.Select(t.Context(), child)
	check(t, err)
	defer next.Close()
	if next.Current != nil {
		t.Fatal("reused outdated parent")
	}
}
