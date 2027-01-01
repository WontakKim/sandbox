package image

import (
	"compress/gzip"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"path"
	"path/filepath"
	"regexp"
	"strings"

	"github.com/klauspost/compress/zstd"
	"github.com/opencontainers/go-digest"
	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"golang.org/x/sys/unix"
)

type Packed struct {
	Reference, Parent         string
	InputDigest, ParentDigest digest.Digest
	Manifest                  oci.Descriptor
	Config                    oci.Image
	Layers                    []oci.Descriptor
	PackedSize                int64
	configBlob                oci.Descriptor
}

func (p *Packed) blobs() []oci.Descriptor {
	return append([]oci.Descriptor{p.Manifest, p.configBlob}, p.Layers...)
}

func validDigest(id digest.Digest) bool {
	return strings.HasPrefix(string(id), "sha256:") && id.Validate() == nil
}

func blobPath(dir string, id digest.Digest) string {
	return filepath.Join(dir, "blobs", "sha256", id.Encoded())
}

func regular(file string) (*os.File, error) {
	fd, err := unix.Open(file, unix.O_CLOEXEC|unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: file, Err: err}
	}
	f := os.NewFile(uintptr(fd), file)
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		f.Close()
		return nil, err
	}
	if st.Mode&unix.S_IFMT != unix.S_IFREG || st.Nlink != 1 || !private(&st) {
		f.Close()
		return nil, fmt.Errorf("unsafe image file %q", file)
	}
	return f, nil
}

func metadata(file string) ([]byte, error) {
	f, err := regular(file)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	// Metadata is untrusted JSON. Layer contents are streamed separately.
	const limit = 16 << 20
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if len(data) > limit {
		return nil, errors.New("OCI metadata exceeds 16 MiB")
	}
	return data, err
}

func readMetadataBlob(dir string, id digest.Digest) ([]byte, error) {
	if !validDigest(id) {
		return nil, errors.New("expected a SHA-256 image digest")
	}
	data, err := metadata(blobPath(dir, id))
	if err != nil {
		return nil, err
	}
	if digest.FromBytes(data) != id {
		return nil, fmt.Errorf("wrong digest for OCI blob %s", id)
	}
	return data, nil
}

func linuxARM64(p *oci.Platform) bool {
	return p != nil && p.OS == "linux" && p.Architecture == "arm64" && (p.Variant == "" || p.Variant == "v8")
}

func localDescriptor(d oci.Descriptor) bool {
	return validDigest(d.Digest) && d.Size > 0 && len(d.URLs) == 0 && d.Data == nil && d.ArtifactType == "" && (d.Platform == nil || linuxARM64(d.Platform))
}

// BuildKit can report either a manifest digest or the digest of an index.
// Only the selected manifest (never the exporter index) becomes a reference.
func verifyOutput(ctx context.Context, dir string, root digest.Digest) (*Packed, error) {
	p, err := readOutput(dir, root)
	if err != nil {
		return nil, err
	}
	if err := p.verifyLayers(ctx, dir); err != nil {
		return nil, err
	}
	return p, nil
}

func readOutput(dir string, root digest.Digest) (*Packed, error) {
	data, err := readMetadataBlob(dir, root)
	if err != nil {
		return nil, err
	}
	var index oci.Index
	if err := decodeMetadata(data, &index, false); err != nil {
		return nil, err
	}
	selected := oci.Descriptor{MediaType: oci.MediaTypeImageManifest, Digest: root, Size: int64(len(data))}
	if index.MediaType == oci.MediaTypeImageIndex {
		if index.SchemaVersion != 2 || index.Subject != nil || index.ArtifactType != "" {
			return nil, errors.New("invalid OCI image index")
		}
		var count int
		for _, d := range index.Manifests {
			if linuxARM64(d.Platform) {
				count++
				selected = d
			}
		}
		if count != 1 {
			return nil, errors.New("expected exactly one Linux ARM64 image manifest")
		}
	}
	return readPacked(dir, selected)
}

func decodeBlob(dir string, d oci.Descriptor, media string, target any) error {
	if !localDescriptor(d) || d.MediaType != media {
		return fmt.Errorf("expected local %s descriptor", media)
	}
	data, err := readMetadataBlob(dir, d.Digest)
	if err != nil {
		return err
	}
	if int64(len(data)) != d.Size {
		return fmt.Errorf("wrong size for OCI blob %s", d.Digest)
	}
	return decodeMetadata(data, target, false)
}

func readPacked(dir string, desc oci.Descriptor) (*Packed, error) {
	var m oci.Manifest
	if err := decodeBlob(dir, desc, oci.MediaTypeImageManifest, &m); err != nil {
		return nil, err
	}
	if m.SchemaVersion != 2 || m.MediaType != oci.MediaTypeImageManifest || m.ArtifactType != "" || m.Subject != nil || len(m.Layers) == 0 {
		return nil, errors.New("invalid OCI image manifest")
	}
	p := &Packed{Manifest: desc, configBlob: m.Config, Layers: m.Layers, PackedSize: desc.Size + m.Config.Size}
	if err := decodeBlob(dir, m.Config, oci.MediaTypeImageConfig, &p.Config); err != nil {
		return nil, err
	}
	if !linuxARM64(&p.Config.Platform) || p.Config.RootFS.Type != "layers" || len(p.Config.RootFS.DiffIDs) != len(m.Layers) || !validStartup(p.Config.Config) {
		return nil, errors.New("expected a Linux ARM64 sandbox image with a valid command, HOME and PATH")
	}
	for i, d := range m.Layers {
		if !localDescriptor(d) || !validDigest(p.Config.RootFS.DiffIDs[i]) {
			return nil, fmt.Errorf("invalid OCI layer %d", i)
		}
		switch d.MediaType {
		case oci.MediaTypeImageLayer, oci.MediaTypeImageLayerGzip, oci.MediaTypeImageLayerZstd:
		default:
			return nil, fmt.Errorf("unsupported OCI layer media type %q", d.MediaType)
		}
		p.PackedSize += d.Size
		if p.PackedSize < 0 {
			return nil, errors.New("OCI image size overflow")
		}
	}
	return p, nil
}

var (
	argument   = regexp.MustCompile(`^[a-zA-Z0-9_./-]+$`)
	executable = regexp.MustCompile(`^` + filename + `$`)
)

func imagePath(s string) bool {
	return path.IsAbs(s) && !strings.HasPrefix(s, "//") && !strings.Contains("/"+s+"/", "/../") && !strings.HasPrefix(path.Clean(s)+"/", "/workspace/")
}

func validStartup(c oci.ImageConfig) bool {
	if c.User != "sandbox" || len(c.Entrypoint) != 0 || len(c.Cmd) == 0 {
		return false
	}
	for _, arg := range c.Cmd {
		if !argument.MatchString(arg) {
			return false
		}
	}
	cmd := c.Cmd[0]
	if !executable.MatchString(path.Base(cmd)) || strings.HasSuffix(cmd, "/") || (strings.Contains(cmd, "/") && !imagePath(cmd)) {
		return false
	}
	var homes, paths int
	for _, entry := range c.Env {
		name, value, ok := strings.Cut(entry, "=")
		if !ok || name == "" || strings.ContainsRune(entry, 0) {
			return false
		}
		switch name {
		case "HOME":
			homes++
			if value != "/home/sandbox" {
				return false
			}
		case "PATH":
			paths++
			for dir := range strings.SplitSeq(value, ":") {
				if !imagePath(dir) {
					return false
				}
			}
		}
	}
	return homes == 1 && paths == 1
}

func (p *Packed) verifyLayers(ctx context.Context, dir string) error {
	for i, d := range p.Layers {
		if err := verifyLayer(ctx, dir, d, p.Config.RootFS.DiffIDs[i]); err != nil {
			return fmt.Errorf("layer %d: %w", i, err)
		}
	}
	return nil
}

func verifyLayer(ctx context.Context, dir string, d oci.Descriptor, diffID digest.Digest) error {
	f, err := regular(blobPath(dir, d.Digest))
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if info.Size() != d.Size {
		return errors.New("wrong layer size")
	}
	packed := d.Digest.Verifier()
	plain := diffID.Verifier()
	var src io.Reader = io.TeeReader(f, packed)
	switch d.MediaType {
	case oci.MediaTypeImageLayerGzip:
		r, err := gzip.NewReader(src)
		if err != nil {
			return err
		}
		defer r.Close()
		src = r
	case oci.MediaTypeImageLayerZstd:
		r, err := zstd.NewReader(src, zstd.WithDecoderConcurrency(1))
		if err != nil {
			return err
		}
		defer r.Close()
		src = r
	}
	buf := make([]byte, 128<<10)
	for {
		if err := ctx.Err(); err != nil {
			return err
		}
		n, err := src.Read(buf)
		if _, writeErr := plain.Write(buf[:n]); writeErr != nil {
			return writeErr
		}
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
	}
	if !packed.Verified() || !plain.Verified() {
		return errors.New("layer digest or DiffID mismatch")
	}
	return nil
}
