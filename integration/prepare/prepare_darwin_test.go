//go:build vm_live

package prepare_test

import (
	"archive/tar"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/opencontainers/go-digest"
	"github.com/opencontainers/image-spec/specs-go"
	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/image"
	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func temp(t *testing.T) string {
	t.Helper()
	path, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	return path
}

func layer(t *testing.T, files map[string][]byte) []byte {
	var b bytes.Buffer
	w := tar.NewWriter(&b)
	for name, data := range files {
		check(t, w.WriteHeader(&tar.Header{Name: name, Mode: 0755, Size: int64(len(data))}))
		_, err := w.Write(data)
		check(t, err)
	}
	check(t, w.Close())
	return b.Bytes()
}

// Stand in for BuildKit's export only. Both references go through normal
// publication, verified Store pins and the production offline VM.
func publish(t *testing.T, s *image.Store, root, name, from string, layers ...[]byte) *image.Pin {
	t.Helper()
	ctx := t.Context()
	dir := filepath.Join(root, "images/global", name)
	check(t, os.MkdirAll(dir, 0700))
	check(t, os.WriteFile(dir+"/Containerfile", []byte("FROM "+from+"\n"), 0600))
	definition, err := image.CaptureNamed(root, name)
	check(t, err)
	build, err := s.Select(ctx, definition)
	check(t, err)
	defer build.Close()
	stage := temp(t)
	check(t, os.Chmod(stage, 0700))
	in, err := build.Stage(stage, nil)
	check(t, err)
	put := func(media string, data []byte) oci.Descriptor {
		d := oci.Descriptor{Digest: digest.FromBytes(data), MediaType: media, Size: int64(len(data))}
		check(t, content.WriteBlob(ctx, in.Output, rand.Text(), bytes.NewReader(data), d))
		return d
	}
	m := oci.Manifest{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageManifest}
	cfg := oci.Image{Platform: oci.Platform{OS: "linux", Architecture: "arm64"}, Config: oci.ImageConfig{User: "sandbox", Cmd: []string{"/marker"}, Env: []string{"HOME=/home/sandbox", "PATH=/bin"}}, RootFS: oci.RootFS{Type: "layers"}}
	for _, data := range layers {
		d := put(oci.MediaTypeImageLayer, data)
		m.Layers = append(m.Layers, d)
		cfg.RootFS.DiffIDs = append(cfg.RootFS.DiffIDs, d.Digest)
	}
	raw, err := json.Marshal(cfg)
	check(t, err)
	m.Config = put(oci.MediaTypeImageConfig, raw)
	raw, err = json.Marshal(m)
	check(t, err)
	check(t, in.Publish(ctx, put(m.MediaType, raw).Digest))
	p, err := s.Pin(ctx, definition.Reference())
	check(t, err)
	t.Cleanup(func() { check(t, p.Close()) })
	return p
}

func TestPrepareLateImage(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 90*time.Second)
	defer cancel()
	home := temp(t)
	journal, err := state.Open(home)
	check(t, err)
	root := home + "/.sbx"
	s, err := image.Open(root)
	check(t, err)
	system := os.Getenv("SBX_TEST_SYSTEM")
	fixture, err := os.ReadFile(os.Getenv("SBX_TEST_MARKER"))
	check(t, err)
	base := layer(t, map[string][]byte{"marker": fixture, "old": nil, "value": []byte("first"), "etc/passwd": []byte("sandbox:x:1286:1287::/home/sandbox:/marker\n")})
	const extra = 128 << 20
	suffix := layer(t, map[string][]byte{".wh.old": nil, "value": []byte("second"), "large": make([]byte, extra)})
	first := publish(t, s, root, "base", "alpine", base)
	second := publish(t, s, root, "other", "sbx/base:latest", base, suffix)
	p, err := s.Prepare(ctx, first, journal, system, nil)
	check(t, err)
	defer p.Close()
	project := temp(t)
	check(t, os.Mkdir(project+"/.sbx", 0700))
	workspace, err := journal.Resolve(project)
	check(t, err)
	owner, err := journal.Start(ctx, workspace)
	check(t, err)
	defer func() {
		if err := owner.Finish(context.Background(), vm.Detached); err != nil {
			owner.Close()
			t.Error(err)
		}
	}()
	disk, err := owner.CreateDisk(ctx, storage.RuntimeSize(vm.RuntimeMemory), 64<<20)
	check(t, err)
	record := owner.Record()
	m, err := vm.Start(ctx, vm.Config{SystemDir: system, Mode: wire.Mode_RUNTIME, RunID: record.RunID, Kind: wire.Disk_NEW, Disk: disk, Workspace: &record, Policy: &network.Policy{Default: "deny"}})
	check(t, err)
	defer func() {
		if err := m.Close(); err != nil {
			t.Error(err)
		}
	}()
	check(t, owner.SetBootID(ctx, m.Identity.BootId))
	client, err := guest.New(journal, m.Client, m.Identity)
	check(t, err)
	check(t, client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Configure{Configure: m.Configure}}))
	tag, rel, err := m.Share(owner.Record(), project, true)
	check(t, err)
	mount := &wire.Mount{Tag: tag, RelativePath: rel, Target: "/workspace", Kind: wire.Mount_PROJECT, Writable: true}
	create := func(prepared *image.Prepared, pin *image.Pin, name string) {
		t.Helper()
		check(t, prepared.Mount(ctx, owner, client))
		check(t, prepared.Close())
		ct := &wire.CreateContainer{ContainerId: name, ManifestDigest: string(pin.Manifest.Digest), User: "sandbox", Mounts: []*wire.Mount{mount}}
		check(t, client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_CreateContainer{CreateContainer: ct}}))
	}
	run := func(name, want string) {
		t.Helper()
		var out bytes.Buffer
		process := &wire.Process{ProcessId: rand.Text(), ContainerId: name, Args: []string{"/marker"}, Environment: map[string]string{"HOME": "/home/sandbox", "PATH": "/bin"}}
		result, err := client.Execute(ctx, process, nil, func(e *wire.ExecuteEvent) error { _, err := out.Write(e.GetOutput().GetStdout()); return err })
		check(t, err)
		code, ok := result.GetStatus().(*rpc.Exit_Code)
		if !ok || code.Code != 0 || out.String() != want {
			t.Fatalf("%s: %v output %q, want %q", name, result, out.String(), want)
		}
	}
	create(p, first, "a")
	run("a", "first+old")
	if owner.Record().Images[0].Size >= extra {
		t.Fatal("fixture does not force filesystem growth")
	}
	late, err := s.Prepare(ctx, second, journal, system, nil)
	check(t, err)
	defer late.Close()
	create(late, second, "b")
	images := owner.Record().Images
	if len(images) != 2 || !images[0].ReadOnly || !images[1].ReadOnly || images[0].ID == images[1].ID || images[0].Size >= images[1].Size {
		t.Fatal("missing independent, grown read-only roots", images)
	}
	run("b", "second")
	check(t, s.Prune(ctx, journal, true, func(entries []image.CacheEntry) error {
		if len(entries) != 2 {
			t.Fatal("expected both prepared images", entries)
		}
		return nil
	}))
	for _, pin := range []*image.Pin{first, second} {
		if _, err := os.Lstat(root + "/cache/prepared/" + pin.Reference); !errors.Is(err, os.ErrNotExist) {
			t.Fatal("cache still present", err)
		}
	}
	run("b", "second")
	run("a", "first+old")
	for _, id := range []string{"b", "a"} {
		check(t, client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_StopContainer{StopContainer: &wire.StopContainer{ContainerId: id}}}))
	}
	check(t, client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}))
}

func TestPrepareFailure(t *testing.T) {
	home := temp(t)
	journal, err := state.Open(home)
	check(t, err)
	root := home + "/.sbx"
	s, err := image.Open(root)
	check(t, err)
	input := layer(t, map[string][]byte{"value": []byte("missing sandbox account")})
	valid := publish(t, s, root, "valid", "alpine", input, layer(t, map[string][]byte{"etc/passwd": []byte("sandbox:x:1286:1287::/home/sandbox:/marker\n")}))
	control, err := s.Prepare(t.Context(), valid, journal, os.Getenv("SBX_TEST_SYSTEM"), nil)
	check(t, err)
	check(t, control.Close())
	invalid := publish(t, s, root, "invalid", "alpine", input)
	if p, err := s.Prepare(t.Context(), invalid, journal, os.Getenv("SBX_TEST_SYSTEM"), nil); err == nil {
		p.Close()
		t.Fatal("published rejected root")
	} else if !errors.Is(err, image.ErrUnpack) {
		t.Fatalf("did not reach Guest root verification: %v", err)
	}
	if _, err := os.Stat(root + "/cache/prepared/" + invalid.Reference); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("exposed failed preparation", err)
	}
	for _, path := range []string{"cache/staging", "state/operations"} {
		files, err := os.ReadDir(filepath.Join(root, path))
		check(t, err)
		if len(files) != 0 {
			t.Errorf("leaked %s", path)
		}
	}
}
