package image

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"path"
	"path/filepath"
	"strings"

	"github.com/klauspost/compress/zstd"
	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/storage"
)

const preparationBlock = 4096

type preparationUsage struct {
	data, inodes, directoryBytes int64
}

// PreparationSize scans a live pin on a prepared cache miss. It returns the
// initial logical disk size and the physical space to check, both in bytes.
func (p *Pin) PreparationSize(ctx context.Context) (size, required int64, err error) {
	if len(p.Layers) == 0 || len(p.files) != len(p.Layers)+2 {
		return 0, 0, errors.New("image layers not pinned")
	}
	var usage preparationUsage
	for i, layer := range p.Layers {
		// Read the already pinned descriptor after the manifest and config.
		file := p.files[i+2]
		info, err := file.Stat()
		if err != nil {
			return 0, 0, err
		}
		if !localDescriptor(layer) || info.Size() != layer.Size {
			return 0, 0, errors.New("invalid pinned layer")
		}
		if err := usage.scan(ctx, io.NewSectionReader(file, 0, layer.Size), layer); err != nil {
			return 0, 0, fmt.Errorf("size layer %d: %w", i, err)
		}
	}
	return usage.capacity()
}

type scanReader struct {
	ctx context.Context
	r   io.Reader
}

func (r scanReader) Read(buf []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	return r.r.Read(buf)
}

func (u *preparationUsage) scan(ctx context.Context, r io.Reader, layer oci.Descriptor) error {
	packed := layer.Digest.Verifier()
	src := io.TeeReader(scanReader{ctx, r}, packed)
	switch layer.MediaType {
	case oci.MediaTypeImageLayer:
	case oci.MediaTypeImageLayerGzip:
		gz, err := gzip.NewReader(src)
		if err != nil {
			return err
		}
		defer gz.Close()
		src = scanReader{ctx, gz}
	case oci.MediaTypeImageLayerZstd:
		z, err := zstd.NewReader(src, zstd.WithDecoderConcurrency(1))
		if err != nil {
			return err
		}
		defer z.Close()
		src = scanReader{ctx, z}
	default:
		return errors.New("unsupported OCI layer media type")
	}
	if err := u.scanTar(src); err != nil {
		return err
	}
	if _, err := io.Copy(io.Discard, src); err != nil {
		return err
	}
	if !packed.Verified() {
		return errors.New("pinned layer digest mismatch")
	}
	return nil
}

func (u *preparationUsage) scanTar(r io.Reader) error {
	tr := tar.NewReader(r)
	var previousDir string
	for {
		h, err := tr.Next()
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
		if h.Size < 0 {
			return errors.New("negative layer entry size")
		}
		if !filepath.IsLocal(h.Name) || h.Typeflag == tar.TypeLink && !filepath.IsLocal(h.Linkname) {
			return errors.New("unsafe layer path")
		}
		name := path.Clean(h.Name)
		// Allow the eight-byte directory record header, alignment and slack
		// for half-full blocks after directory splits.
		record := 2 * (8 + int64(len(path.Base(name))) + 3)
		if record > math.MaxInt64-u.directoryBytes {
			return errors.New("directory size overflow")
		}
		u.directoryBytes += record
		dir := path.Dir(name)
		// The Guest creates missing parents. Remember only adjacent siblings;
		// counting repeated paths again is safer than keeping a path index.
		var parents int64
		if dir != "." && dir != previousDir {
			parents = int64(strings.Count(dir, "/") + 1)
		}
		previousDir = dir
		blocks := parents + h.Size/preparationBlock
		if h.Size%preparationBlock != 0 {
			blocks++
		}
		if h.Typeflag == tar.TypeDir {
			previousDir = name
			blocks++
		}
		if h.Typeflag == tar.TypeSymlink {
			blocks++
		}
		if len(h.Xattrs) > 0 {
			blocks++
		}
		if blocks > (math.MaxInt64-u.data)/preparationBlock {
			return errors.New("image data size overflow")
		}
		u.data += blocks * preparationBlock
		u.inodes += parents + 1
		if u.inodes > math.MaxInt64/preparationBlock {
			return errors.New("image inode demand overflow")
		}
	}
}

func (u preparationUsage) capacity() (size, required int64, err error) {
	payload, err := storage.PreparedSize(u.data, 0, u.directoryBytes, 0)
	if err != nil {
		return 0, 0, err
	}
	// Guest mkfs.ext4 -i 4096: allow a 256-byte inode and 1/32 for
	// bitmaps, group descriptors, backups and extents per 4 KiB of disk.
	// Budget the journal at 1/32 of capacity or 16 MiB for small volumes.
	const metadata = 256 + 128
	const journal = 128
	const minJournal = 16 << 20
	const usable = preparationBlock - metadata
	payload = max(payload, u.inodes*preparationBlock)
	if payload > (math.MaxInt64/preparationBlock)*(usable-journal) {
		return 0, 0, errors.New("preparation disk size overflow")
	}
	blocks := max((payload-1)/(usable-journal)+1, (payload+minJournal-1)/usable+1)
	return blocks * preparationBlock, u.data + u.directoryBytes + blocks*metadata + max(minJournal, blocks*journal), nil
}
