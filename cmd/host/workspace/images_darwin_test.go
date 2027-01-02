package workspace

import (
	"os"
	"strings"
	"testing"
	"time"

	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/image"
	"sbx/proto/host"
)

func imageRow(t *testing.T, rows []*host.Image, source, name string) *host.Image {
	t.Helper()
	for _, row := range rows {
		if row.Source == source && row.Name == name {
			return row
		}
	}
	t.Fatalf("missing %s/%s in %v", source, name, rows)
	return nil
}

func TestImageReadiness(t *testing.T) {
	ubuntu, err := image.Builtin("ubuntu")
	checkRequest(t, err)
	child, err := image.Builtin("pi")
	checkRequest(t, err)
	parentID, childID := digest.FromString("original"), digest.FromString("child")
	packed := []image.Packed{
		{Reference: ubuntu.Reference(), Manifest: oci.Descriptor{Digest: parentID}, InputDigest: ubuntu.InputDigest(""), PackedSize: 1024},
		{Reference: child.Reference(), Manifest: oci.Descriptor{Digest: childID}, Parent: ubuntu.Reference(), ParentDigest: parentID, InputDigest: child.InputDigest(parentID), PackedSize: 5678},
		{Reference: "global/archived", Manifest: oci.Descriptor{Digest: parentID}, PackedSize: 1024},
		{Reference: "workspace/" + strings.Repeat("e", 64), Manifest: oci.Descriptor{Digest: childID}},
	}
	cache := []image.CacheEntry{{Reference: child.Reference(), Current: true, Manifest: childID, LogicalBytes: 8192, AllocatedBytes: 4096}}
	inventory := func() *host.Image {
		rows := describeImages([]*image.Definition{ubuntu, child}, packed, cache, "", false)
		if imageRow(t, rows, "global", "archived").GetPackedBytes() != 1024 {
			t.Fatal("lost standalone publication")
		}
		for _, row := range rows {
			if row.Source == "workspace" {
				t.Fatal("another project's image exposed")
			}
		}
		return imageRow(t, rows, "builtin", "pi")
	}
	if row := inventory(); row.Status != "ready" || row.GetPackedBytes() != 5678 || row.GetUnpackedBytes() != 8192 {
		t.Fatal(row)
	}
	cache[0].Manifest = parentID
	if row := inventory(); row.Status == "ready" || row.UnpackedBytes != nil {
		t.Fatal(row)
	}
	cache[0].Manifest, cache[0].Current = childID, false
	if row := inventory(); row.Status == "ready" || row.UnpackedBytes != nil {
		t.Fatal(row)
	}
	cache[0].Current = true
	packed[0].Manifest.Digest = digest.FromString("replacement")
	if row := inventory(); !strings.Contains(row.Status, "outdated") {
		t.Fatal(row)
	}
}

func TestImageDiscovery(t *testing.T) {
	h := requestFixture(t)
	root := h.home + "/.sbx/images/global/"
	for _, name := range []string{"valid", "broken"} {
		checkRequest(t, os.MkdirAll(root+name, 0700))
	}
	putRequestFile(t, root+"valid/Containerfile", "FROM sbx/ubuntu:latest\nRUN true\n")
	putRequestFile(t, root+"broken/Containerfile", "SECRET_INVALID\n")
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\nRUN true\n")
	list := func() []*host.Image {
		rows, err := listImages(t.Context(), h.home, h.store, h.owner.Path)
		checkRequest(t, err)
		imageRow(t, rows, "builtin", "ubuntu")
		imageRow(t, rows, "global", "valid")
		var incomplete bool
		for _, row := range rows {
			if strings.Contains(row.String(), "SECRET") || strings.Contains(row.String(), h.home) {
				t.Fatal(row)
			}
			incomplete = incomplete || strings.Contains(row.Status, "incomplete")
		}
		if !incomplete {
			t.Fatal("silently dropped invalid recipe")
		}
		return rows
	}
	if row := imageRow(t, list(), "workspace", "current"); !strings.Contains(row.Status, "unavailable") {
		t.Fatal(row)
	}
	launchAuthority(t, h)
	if row := imageRow(t, list(), "workspace", "current"); row.Status != "available" || row.PackedBytes != nil {
		t.Fatal(row)
	}
}

func TestCacheUsage(t *testing.T) {
	entry := image.CacheEntry{Reference: "global/ruby", AllocatedBytes: 456, LogicalBytes: 1234}
	row := cacheRow(entry)
	if row.Name != "ruby" || row.Source != "global" || row.AllocatedBytes != 456 || row.LastUsedUnix != 0 || row.ExclusiveBytes != nil {
		t.Fatal(row)
	}
	entry.LastUsed = time.Unix(1234, 0)
	entry.ExclusiveBytes = new(int64)
	if row := cacheRow(entry); row.ExclusiveBytes == nil || *row.ExclusiveBytes != 0 || row.LastUsedUnix != 1234 {
		t.Fatal(row)
	}
}
