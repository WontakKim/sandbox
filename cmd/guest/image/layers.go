package image

import (
	"archive/tar"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/containerd/containerd/v2/pkg/archive"
	"github.com/klauspost/compress/zstd"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"

	"sbx/proto/guest"
)

var digestPattern = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

func ValidDigest(value string) bool { return digestPattern.MatchString(value) }

func Open(dir, digest, suffix string) (*os.File, error) {
	if !ValidDigest(digest) {
		return nil, errors.New("invalid image digest")
	}
	f, err := os.OpenFile(filepath.Join(dir, digest[7:]+suffix), os.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() {
		f.Close()
		return nil, errors.New("expected a regular image file")
	}
	return f, nil
}

// Apply requires an unpublished filesystem. A failed verification invalidates
// the entire disk, including any changes made before the failure.
func Apply(ctx context.Context, dir, root string, layers []*guest.Layer) error {
	for i, layer := range layers {
		if err := apply(ctx, dir, root, layer); err != nil {
			return fmt.Errorf("apply layer %d: %w", i, err)
		}
	}
	return nil
}

func apply(ctx context.Context, dir, root string, l *guest.Layer) error {
	if !ValidDigest(l.GetDiffId()) || l.SizeBytes == 0 {
		return errors.New("invalid layer descriptor")
	}
	f, err := Open(dir, l.Digest, "")
	if err != nil {
		return err
	}
	defer f.Close()
	hash := sha256.New()
	n, err := io.Copy(hash, f)
	if err != nil {
		return err
	}
	if uint64(n) != l.SizeBytes || fmt.Sprintf("sha256:%x", hash.Sum(nil)) != l.Digest {
		return errors.New("packed layer size or digest mismatch")
	}
	if _, err = f.Seek(0, 0); err != nil {
		return err
	}
	var raw io.Reader = f
	switch l.MediaType {
	case oci.MediaTypeImageLayer:
	case oci.MediaTypeImageLayerGzip, "application/vnd.docker.image.rootfs.diff.tar.gzip":
		gz, err := gzip.NewReader(f)
		if err != nil {
			return err
		}
		defer gz.Close()
		raw = gz
	case oci.MediaTypeImageLayerZstd:
		z, err := zstd.NewReader(f, zstd.WithDecoderConcurrency(1))
		if err != nil {
			return err
		}
		defer z.Close()
		raw = z
	default:
		return errors.New("unsupported OCI layer media type")
	}
	hash.Reset()
	stream := io.TeeReader(raw, hash)
	if _, err := archive.Apply(ctx, root, stream, archive.WithFilter(safeEntry)); err != nil {
		return err
	}
	// The DiffID covers tar padding after the end marker too.
	if _, err := io.Copy(io.Discard, stream); err != nil {
		return err
	}
	if fmt.Sprintf("sha256:%x", hash.Sum(nil)) != l.DiffId {
		return errors.New("unpacked layer DiffID mismatch")
	}
	return nil
}

func safeEntry(h *tar.Header) (bool, error) {
	if !filepath.IsLocal(h.Name) || h.Typeflag == tar.TypeLink && !filepath.IsLocal(h.Linkname) ||
		h.Typeflag == tar.TypeBlock || h.Typeflag == tar.TypeChar {
		return false, errors.New("unsafe layer entry")
	}
	for key := range h.PAXRecords {
		if strings.HasPrefix(key, "SCHILY.xattr.trusted.") || strings.HasPrefix(key, "SCHILY.xattr.user.overlay.") {
			return false, errors.New("unsafe overlay attribute")
		}
	}
	return true, nil
}
