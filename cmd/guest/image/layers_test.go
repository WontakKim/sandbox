package image

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"errors"
	"fmt"
	"os"
	"testing"

	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"google.golang.org/protobuf/proto"

	"sbx/proto/guest"
)

func fixtureLayer(t *testing.T, dir string, compressed bool, files map[string]string) *guest.Layer {
	t.Helper()
	var raw bytes.Buffer
	tw := tar.NewWriter(&raw)
	for name, data := range files {
		if err := tw.WriteHeader(&tar.Header{Name: name, Size: int64(len(data)), Mode: 0644, Uid: os.Getuid(), Gid: os.Getgid()}); err != nil {
			t.Fatal(err)
		}
		if _, err := tw.Write([]byte(data)); err != nil {
			t.Fatal(err)
		}
	}
	if err := tw.Close(); err != nil {
		t.Fatal(err)
	}
	data := raw.Bytes()
	media := oci.MediaTypeImageLayer
	if compressed {
		var packed bytes.Buffer
		w := gzip.NewWriter(&packed)
		if _, err := w.Write(data); err != nil {
			t.Fatal(err)
		}
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
		data = packed.Bytes()
		media = oci.MediaTypeImageLayerGzip
	}
	name := fmt.Sprintf("%x", sha256.Sum256(data))
	if err := os.WriteFile(dir+"/"+name, data, 0600); err != nil {
		t.Fatal(err)
	}
	return &guest.Layer{MediaType: media, DiffId: fmt.Sprintf("sha256:%x", sha256.Sum256(raw.Bytes())), Digest: "sha256:" + name, SizeBytes: uint64(len(data))}
}

func TestOrderedLayers(t *testing.T) {
	dir, root := t.TempDir(), t.TempDir()
	first := fixtureLayer(t, dir, false, map[string]string{"old": "gone", "replace": "first", "d/lower": "hidden"})
	second := fixtureLayer(t, dir, true, map[string]string{".wh.old": "", "replace": "second", "d/.wh..wh..opq": "", "d/new": "added"})
	if err := Apply(t.Context(), dir, root, []*guest.Layer{first, second}); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{"replace": "second", "d/new": "added"} {
		if data, err := os.ReadFile(root + "/" + name); err != nil || string(data) != want {
			t.Fatalf("%s: %q, %v", name, data, err)
		}
	}
	for _, gone := range []string{"old", ".wh.old", "d/lower"} {
		if _, err := os.Lstat(root + "/" + gone); !errors.Is(err, os.ErrNotExist) {
			t.Errorf("%s: %v", gone, err)
		}
	}
	for _, edit := range []func(*guest.Layer){func(l *guest.Layer) { l.SizeBytes++ },
		func(l *guest.Layer) { l.DiffId = first.DiffId },
		func(l *guest.Layer) { l.MediaType = "text/plain" },
		func(l *guest.Layer) { l.Digest = "sha256:../escape" }} {
		bad := proto.CloneOf(second)
		edit(bad)
		if err := Apply(t.Context(), dir, t.TempDir(), []*guest.Layer{bad}); err == nil {
			t.Errorf("accepted %v", bad)
		}
	}
	if err := os.WriteFile(dir+"/"+first.Digest[7:], make([]byte, first.SizeBytes), 0600); err != nil {
		t.Fatal(err)
	}
	if err := Apply(t.Context(), dir, t.TempDir(), []*guest.Layer{first}); err == nil {
		t.Fatal("accepted changed packed bytes")
	}
}

func TestPackedApprovalBeforeExtraction(t *testing.T) {
	dir, root := t.TempDir(), t.TempDir()
	l := fixtureLayer(t, dir, true, map[string]string{"artifact": "unchanged"})
	path := dir + "/" + l.Digest[7:]
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	// A different gzip mtime keeps the length, tar payload and DiffID intact.
	data[4] ^= 1
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := Apply(t.Context(), dir, root, []*guest.Layer{l}); err == nil {
		t.Fatal("accepted an unapproved representation")
	}
	if files, err := os.ReadDir(root); err != nil || len(files) != 0 {
		t.Fatal("applied before packed verification", err)
	}
}

func TestPreparedImageOpen(t *testing.T) {
	dir := t.TempDir()
	digest := fmt.Sprintf("sha256:%x", sha256.Sum256([]byte("approved")))
	path := dir + "/" + digest[7:] + ".ext4"
	if err := os.WriteFile(path, []byte("image"), 0600); err != nil {
		t.Fatal(err)
	}
	f, err := Open(dir, digest, ".ext4")
	if err != nil {
		t.Fatal(err)
	}
	if _, err = f.Write([]byte("write")); err == nil {
		t.Fatal("opened writable")
	}
	f.Close()
	if err := os.Rename(path, path+".other"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(path+".other", path); err != nil {
		t.Fatal(err)
	}
	if f, err := Open(dir, digest, ".ext4"); err == nil {
		f.Close()
		t.Fatal("followed image symlink")
	}
}
