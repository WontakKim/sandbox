package image

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"context"
	"errors"
	"io"
	"math"
	"os"
	"strconv"
	"strings"
	"testing"

	"github.com/klauspost/compress/zstd"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
)

func pinTar(t *testing.T, layers ...[]byte) *Pin {
	t.Helper()
	root, f, index := seeded(t)
	f.manifest.Layers = nil
	f.config.RootFS.DiffIDs = nil
	for i, data := range layers {
		f.config.RootFS.DiffIDs = append(f.config.RootFS.DiffIDs, sum(data))
		media := oci.MediaTypeImageLayer
		switch i {
		case 1:
			media = oci.MediaTypeImageLayerGzip
			var buf bytes.Buffer
			w := gzip.NewWriter(&buf)
			_, err := w.Write(data)
			check(t, err)
			check(t, w.Close())
			data = buf.Bytes()
		case 2:
			media = oci.MediaTypeImageLayerZstd
			w, err := zstd.NewWriter(nil)
			check(t, err)
			data = w.EncodeAll(data, nil)
			check(t, w.Close())
		}
		f.manifest.Layers = append(f.manifest.Layers, put(t, f.dir, media, data))
	}
	manifest := f.finish(t)
	manifest.Platform = &f.config.Platform
	manifest.Annotations = index.Manifests[0].Annotations
	index.Manifests[0] = manifest
	write(t, f.dir+"/index.json", string(encoded(t, index)))
	store, err := Open(root)
	check(t, err)
	pin, err := store.Pin(t.Context(), "builtin/ubuntu")
	check(t, err)
	t.Cleanup(func() { check(t, pin.Close()) })
	return pin
}

func checkCapacity(t *testing.T, pin *Pin, data int64) int64 {
	t.Helper()
	size, required, err := pin.PreparationSize(t.Context())
	check(t, err)
	// Budget 256-byte inodes at -i 4096, plus at least a minimal ext4 journal.
	if required < data+size/16+(1<<20) || size%512 != 0 || size-required < max(64<<20, data/20) {
		t.Fatalf("data %d: planned %d bytes, %d physical", data, size, required)
	}
	return size
}

func preparationTar(t *testing.T, entries ...tar.Header) []byte {
	t.Helper()
	var data bytes.Buffer
	tw := tar.NewWriter(&data)
	for i := range entries {
		check(t, tw.WriteHeader(&entries[i]))
		if entries[i].Size > 0 {
			_, err := tw.Write(make([]byte, entries[i].Size))
			check(t, err)
		}
	}
	check(t, tw.Close())
	return data.Bytes()
}

func TestPreparationSize(t *testing.T) {
	data := preparationTar(t, tar.Header{Name: "tool", Size: 4097})
	checkCapacity(t, pinTar(t, data), 8192)
}

func TestPreparationDenseFiles(t *testing.T) {
	entries := make([]tar.Header, 32768)
	for i := range entries {
		entries[i].Name = strconv.Itoa(i)
	}
	empty := checkCapacity(t, pinTar(t, preparationTar(t, entries...)), 0)
	if empty < int64(len(entries))*4096 {
		t.Errorf("%d bytes cannot supply %d inodes at -i 4096", empty, len(entries))
	}

	const count = 8192
	entries = entries[:count]
	for i := range entries {
		entries[i].Size = 1
	}
	dense := checkCapacity(t, pinTar(t, preparationTar(t, entries...)), count*4096)
	single := checkCapacity(t, pinTar(t, preparationTar(t, tar.Header{Name: "one", Size: count})), count)
	if dense <= single {
		t.Errorf("%d one-byte files: %d bytes, one file: %d", count, dense, single)
	}
}

func TestPreparationDenseNames(t *testing.T) {
	// 128K empty files require at least 512 MiB at -i 4096. At this
	// scale, allow at least 8 MiB of journal in addition to the names.
	// Stream distinct layers in batches to avoid retaining a huge archive.
	const count = 128 << 10
	var usage preparationUsage
	entries := make([]tar.Header, 1024)
	for start := 0; start < count; start += len(entries) {
		for i := range entries {
			n := strconv.Itoa(start + i)
			entries[i].Name = strings.Repeat("x", 255-len(n)) + n
		}
		check(t, usage.scanTar(bytes.NewReader(preparationTar(t, entries...))))
	}
	size, required, err := usage.capacity()
	check(t, err)
	if required < size/16+count*255+(8<<20) {
		t.Errorf("insufficient space for directory names: %d physical in %d bytes", required, size)
	}
}

func TestPreparationEntries(t *testing.T) {
	// Absolute symlink targets belong to the image. Neither they nor implicit
	// parent directories are host paths.
	const count = 8192
	entries := make([]tar.Header, 0, count*4)
	for i := range count {
		name := strconv.Itoa(i)
		entries = append(entries,
			tar.Header{Name: name + "/a/b/c/file"},
			tar.Header{Name: name + "-dir/", Typeflag: tar.TypeDir},
			tar.Header{Name: name + "-link", Typeflag: tar.TypeSymlink, Linkname: "/" + strings.Repeat("s", 90)},
			tar.Header{Name: name + "-attr", PAXRecords: map[string]string{"SCHILY.xattr.user.test": strings.Repeat("v", 512)}},
		)
	}
	// Four implicit directories, an explicit directory, a long link and an external xattr.
	checkCapacity(t, pinTar(t, preparationTar(t, entries...)), count*7*4096)
}

func TestPreparationPaths(t *testing.T) {
	for _, entry := range []tar.Header{
		{Name: "../outside"}, {Name: "/absolute"},
		{Name: "link", Typeflag: tar.TypeLink, Linkname: "../target"},
	} {
		if _, _, err := pinTar(t, preparationTar(t, entry)).PreparationSize(t.Context()); err == nil {
			t.Errorf("sized unsafe entry %q -> %q", entry.Name, entry.Linkname)
		}
	}
}

// archive/tar reads GNU sparse PAX records but filters them on write. Using
// an equal-length prefix preserves the record sizes and tar header checksum.
func sparseTar(t *testing.T, name string, size int64) []byte {
	t.Helper()
	data := preparationTar(t, tar.Header{Name: name, PAXRecords: map[string]string{
		"PAX.sparse.major": "0", "PAX.sparse.minor": "1",
		"PAX.sparse.numblocks": "0", "PAX.sparse.size": strconv.FormatInt(size, 10),
	}})
	return bytes.ReplaceAll(data, []byte("PAX.sparse."), []byte("GNU.sparse."))
}

func TestPreparationMixedLayers(t *testing.T) {
	// Guest archive.Apply streams regular files, including the holes. The
	// combined logical data crosses the 64 MiB / 5% reserve threshold.
	const extent = 512 << 20
	raw := sparseTar(t, "base", extent)
	gz := sparseTar(t, "middle", extent)
	zs := sparseTar(t, "last", extent+1)
	checkCapacity(t, pinTar(t, raw), extent)
	checkCapacity(t, pinTar(t, raw, gz), 2*extent)
	checkCapacity(t, pinTar(t, raw, gz, zs), 3*extent+4096)
}

func TestPreparationSizeBoundaries(t *testing.T) {
	// Crossing the 32-bit byte boundary is valid for regular ext4 files.
	const fourGiB = 4 << 30
	checkCapacity(t, pinTar(t, sparseTar(t, "large", fourGiB-1)), fourGiB)
	checkCapacity(t, pinTar(t, sparseTar(t, "large", fourGiB+1)), fourGiB+4096)
	for name, layers := range map[string][][]byte{
		"negative": {preparationTar(t, tar.Header{Name: "dir", Typeflag: tar.TypeDir, Format: tar.FormatGNU, Size: -4096})},
		"rounding": {sparseTar(t, "huge", math.MaxInt64)},
		"sum":      {sparseTar(t, "first", 1<<62), sparseTar(t, "second", 1<<62)},
		// 7.5 EiB plus 5% fits int64, but not with 256 inode bytes per 4096.
		"overhead": {sparseTar(t, "huge", 15<<59)},
	} {
		t.Run(name, func(t *testing.T) {
			if _, _, err := pinTar(t, layers...).PreparationSize(t.Context()); err == nil {
				t.Error("accepted unrepresentable size")
			}
		})
	}
}

type interruptLayer struct {
	io.Reader
	cancel context.CancelFunc
}

func (r interruptLayer) Read(buf []byte) (int, error) {
	n, err := r.Reader.Read(buf)
	r.cancel()
	return n, err
}

func TestPreparationInterrupted(t *testing.T) {
	data := preparationTar(t, tar.Header{Name: "tool", Size: 128 << 10})
	pin := pinTar(t, data)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var usage preparationUsage
	err := usage.scan(ctx, interruptLayer{bytes.NewReader(data), cancel}, pin.Layers[0])
	if !errors.Is(err, context.Canceled) {
		t.Errorf("interrupted layer scan: %v", err)
	}
}

func TestPreparationSource(t *testing.T) {
	data := preparationTar(t, tar.Header{Name: "tool", Size: 4097})
	pin := pinTar(t, data)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, _, err := pin.PreparationSize(ctx); !errors.Is(err, context.Canceled) {
		t.Errorf("cancelled scan: %v", err)
	}
	file, err := pin.LayerPath(0)
	check(t, err)
	write(t, file, string(data)+"trailing data")
	if _, _, err := pin.PreparationSize(t.Context()); err == nil {
		t.Error("sized enlarged blob")
	}
	data[512]++ // Alter file content without changing the length or the tar headers.
	write(t, file, string(data))
	if _, _, err := pin.PreparationSize(t.Context()); err == nil {
		t.Error("sized changed blob")
	}
	// A symlink to matching content must not mask a changed pinned file.
	data[512]--
	other := temp(t) + "/other"
	write(t, other, string(data))
	check(t, os.Rename(file, file+".changed"))
	check(t, os.Symlink(other, file))
	if _, _, err := pin.PreparationSize(t.Context()); err == nil {
		t.Error("followed a substituted blob path")
	}
	pin = pinTar(t, data)
	check(t, pin.Close())
	if _, _, err := pin.PreparationSize(t.Context()); err == nil {
		t.Error("sized released pin")
	}
	if _, _, err := pinTar(t, data[:1024]).PreparationSize(t.Context()); err == nil {
		t.Error("sized truncated tar with valid OCI digest")
	}
}
