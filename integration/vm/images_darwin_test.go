//go:build vm_live

package vm_test

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto/guest"
)

func prepared(t *testing.T, home string) storage.Disk {
	t.Helper()
	layers := directory(t)
	workload, err := os.ReadFile(os.Getenv("SBX_TEST_WORKLOAD"))
	check(t, err)
	var b bytes.Buffer
	w := tar.NewWriter(&b)
	for name, data := range map[string][]byte{"etc/passwd": []byte("sandbox:x:1081:1082::/home/sandbox:/fixture\n"), "fixture": workload} {
		check(t, w.WriteHeader(&tar.Header{Name: name, Mode: 0755, Size: int64(len(data))}))
		_, err = w.Write(data)
		check(t, err)
	}
	check(t, w.Close())
	hex := fmt.Sprintf("%x", sha256.Sum256(b.Bytes()))
	check(t, os.WriteFile(filepath.Join(layers, hex), b.Bytes(), 0600))
	layer := &guest.Layer{Digest: "sha256:" + hex, DiffId: "sha256:" + hex, SizeBytes: uint64(b.Len()), MediaType: "application/vnd.oci.image.layer.v1.tar"}
	d := disk(t)
	m := boot(t, vm.Config{Mode: guest.Mode_PREPARATION, Kind: guest.Disk_NEW, Disk: d, Layers: layers, RunID: runID()})
	configure(t, m)
	p := &guest.Prepare{Tag: vm.LayersTag, ManifestDigest: "sha256:" + strings.Repeat("a", 64), Layers: []*guest.Layer{layer}}
	apply(t, m, &guest.Mutation{Action: &guest.Mutation_Prepare{Prepare: p}})
	stop(t, m, d)
	root, err := storage.Init(home)
	check(t, err)
	path := filepath.Join(root, "cache/prepared/rootfs.ext4")
	check(t, os.Rename(d.Path, path))
	check(t, os.Chmod(path, 0400))
	result, err := storage.InspectDisk(path)
	check(t, err)
	return result
}

func mountImage(t *testing.T, m *vm.Machine, owner *state.Owner, d storage.Disk, hex string) string {
	t.Helper()
	_, err := owner.CloneImage(t.Context(), d, hex)
	check(t, err)
	mount := &guest.MountImage{Tag: vm.ImagesTag, ManifestDigest: "sha256:" + hex}
	apply(t, m, &guest.Mutation{Action: &guest.Mutation_MountImage{MountImage: mount}})
	return mount.ManifestDigest
}
