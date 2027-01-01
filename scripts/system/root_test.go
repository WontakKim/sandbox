package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"errors"
	"io"
	"path/filepath"
	"strings"
	"testing"

	"github.com/Microsoft/hcsshim/ext4/tar2ext4"
)

func TestDiskCompletion(t *testing.T) {
	root := func(w *tar.Writer) error {
		return w.WriteHeader(&tar.Header{Name: "init", Mode: 0755})
	}
	dir := t.TempDir()
	image := filepath.Join(dir, "boot.ext4")
	if err := writeDisk(image, root); err != nil {
		t.Fatal(err)
	}
	if _, err := tar2ext4.ReadExt4SuperBlock(image); err != nil {
		t.Fatal(err)
	}
	interrupted := errors.New("rootfs interrupted after a complete file")
	err := writeDisk(filepath.Join(dir, "broken.ext4"), func(w *tar.Writer) error {
		if err := root(w); err != nil {
			return err
		}
		return interrupted
	})
	if !errors.Is(err, interrupted) {
		t.Fatalf("lost archive failure: %v", err)
	}
}

func rootArchive(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	compressed := gzip.NewWriter(&buf)
	w := tar.NewWriter(compressed)
	for name, value := range files {
		h := &tar.Header{Name: name, Mode: 0755, Size: int64(len(value))}
		if target, ok := strings.CutPrefix(value, "->"); ok {
			h.Typeflag, h.Linkname, h.Size, value = tar.TypeSymlink, target, 0, ""
		}
		if err := w.WriteHeader(h); err != nil {
			t.Fatal(err)
		}
		if _, err := io.WriteString(w, value); err != nil {
			t.Fatal(err)
		}
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	if err := compressed.Close(); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

func checkRoot(t *testing.T, build func(*tar.Writer) error, want map[string]string, absent ...string) {
	t.Helper()
	var buf bytes.Buffer
	w := tar.NewWriter(&buf)
	if err := build(w); err != nil {
		t.Fatal(err)
	}
	if err := w.Close(); err != nil {
		t.Fatal(err)
	}
	r := tar.NewReader(&buf)
	for {
		h, err := r.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			t.Fatal(err)
		}
		for _, name := range absent {
			if h.Name == name {
				t.Errorf("unexpected file %s", name)
			}
		}
		if expected, ok := want[h.Name]; ok {
			data, err := io.ReadAll(r)
			if err != nil {
				t.Fatal(err)
			}
			got := string(data)
			if h.Typeflag == tar.TypeSymlink {
				got = "->" + h.Linkname
			}
			if got != expected {
				t.Errorf("%s = %q, want %q", h.Name, got, expected)
			}
			delete(want, h.Name)
		}
	}
	for name := range want {
		t.Errorf("missing %s", name)
	}
}

func TestBuilder(t *testing.T) {
	alpine := map[string]string{
		"./bin/busybox": "busybox", "./lib/ld-musl-aarch64.so.1": "musl",
		"./lib/libc.musl-aarch64.so.1":        "->ld-musl-aarch64.so.1",
		"./etc/ssl/certs/ca-certificates.crt": "roots", "./usr/lib/os-release": "alpine",
	}
	a := assets{
		alpine: rootArchive(t, alpine),
		ubuntu: rootArchive(t, map[string]string{
			"usr/lib/os-release": "ubuntu", "sbin": "->usr/sbin", "lib": "->usr/lib",
			"usr/sbin/resize2fs": "resize", "etc/resolv.conf": "",
		}),
		guest: []byte("guest"), runc: []byte("runc"), buildkitd: []byte("worker"),
		boot: []byte("boot"), inittab: []byte("once"),
	}
	checkRoot(t, a.builderRoot, map[string]string{
		"usr/lib/os-release": "ubuntu", "etc/inittab": "once", "opt/boot.sh": "boot",
		"sbin": "->usr/sbin", "usr/sbin/init": "->/opt/busybox", "opt/busybox": "busybox",
		"lib": "->usr/lib", "usr/lib/ld-musl-aarch64.so.1": "musl",
		"opt/sbx-guest": "guest", "opt/runc": "runc", "opt/buildkitd": "worker",
		"etc/ssl/certs/ca-certificates.crt": "roots", "usr/sbin/resize2fs": "resize",
	}, "opt/buildctl", "opt/containerd")
	delete(alpine, "./lib/ld-musl-aarch64.so.1")
	a.alpine = rootArchive(t, alpine)
	if err := a.builderRoot(tar.NewWriter(io.Discard)); err == nil {
		t.Fatal("accepted BusyBox without its loader")
	}
}

func TestRuntime(t *testing.T) {
	ubuntu := map[string]string{"usr/lib/os-release": "ubuntu", "usr/bin/apt": "apt"}
	// Ubuntu Base's e2fsprogs uses the multiarch glibc loader and these shared libraries.
	for _, name := range []string{"etc/mke2fs.conf", "usr/sbin/mke2fs", "usr/sbin/resize2fs", "usr/sbin/e2fsck", "usr/lib/ld-linux-aarch64.so.1"} {
		ubuntu[name] = name
	}
	ubuntu["usr/sbin/mkfs.ext4"] = "->mke2fs"
	const lib = "lib/aarch64-linux-gnu/"
	dependencies := []string{
		"ld-linux-aarch64.so.1", "libc.so.6",
		"libblkid.so.1", "libblkid.so.1.1.0", "libcom_err.so.2", "libcom_err.so.2.1",
		"libe2p.so.2", "libe2p.so.2.3", "libext2fs.so.2", "libext2fs.so.2.4",
		"libuuid.so.1", "libuuid.so.1.3.0",
	}
	for _, name := range dependencies {
		ubuntu["usr/"+lib+name] = name
	}
	a := assets{
		alpine: rootArchive(t, map[string]string{
			"./usr/lib/os-release": "alpine", "./etc/inittab": "old",
			"./sbin/init": "->/bin/busybox", "./bin/busybox": "alpine busybox",
		}),
		ubuntu: rootArchive(t, ubuntu), guest: []byte("guest"), runc: []byte("runc"),
		boot: []byte("boot"), inittab: []byte("once"), buildkitd: []byte("worker"),
	}
	want := map[string]string{
		"usr/lib/os-release": "alpine", "etc/inittab": "once", "opt/boot.sh": "boot",
		"sbin/init": "->/bin/busybox", "bin/busybox": "alpine busybox",
		"opt/sbx-guest": "guest", "opt/runc": "runc", "etc/resolv.conf": "",
		"sbin/mkfs.ext4": "->mke2fs", "sbin/mke2fs": "usr/sbin/mke2fs",
		"sbin/e2fsck": "usr/sbin/e2fsck", "sbin/resize2fs": "usr/sbin/resize2fs",
		"lib/ld-linux-aarch64.so.1": "usr/lib/ld-linux-aarch64.so.1",
		"etc/mke2fs.conf":           "etc/mke2fs.conf",
	}
	for _, name := range dependencies {
		want[lib+name] = name
	}
	checkRoot(t, a.runtimeRoot, want, "opt/buildkitd", "usr/bin/apt")
	delete(ubuntu, "usr/sbin/resize2fs")
	a.ubuntu = rootArchive(t, ubuntu)
	if err := a.runtimeRoot(tar.NewWriter(io.Discard)); err == nil {
		t.Fatal("accepted incomplete filesystem tools")
	}
}
