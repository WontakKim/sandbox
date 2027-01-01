package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/Microsoft/hcsshim/ext4/tar2ext4"
	"github.com/klauspost/compress/zstd"
)

var resources = []resource{
	{"kata", "https://github.com/kata-containers/kata-containers/releases/download/4.5.0/kata-static-substrate-4.5.0-arm64.tar.zst",
		38916567, "0d4f6e60f176226dc3419d0bfbf5670da596055a85f2009abaad424807f80ef6"},
	{"alpine", "https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/aarch64/alpine-minirootfs-3.25.1-aarch64.tar.gz",
		4048131, "ec3045bc27d4fdb0a6f4405f7f8a71058477832225c03f853f062e949d442964"},
	{"ubuntu", "https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.5-base-arm64.tar.gz",
		29936675, "a91d5a93010193712d346d761372b7c9db6dfcf093893161c64ca107f05914f2"},
	{"runc", "https://github.com/opencontainers/runc/releases/download/v1.6.1/runc.arm64",
		7863296, "ee5749fa3e7478e8579c4c74db8d83f1a3636ce89f9527a83b573b468ab6eca5"},
	{"buildkit", "https://github.com/moby/buildkit/releases/download/v0.35.2/buildkit-v0.35.2.linux-arm64.tar.gz",
		87133942, "57def7822b3159b49843bcce41adde80f5622d0f28352acd5779a082b6ab9eb1"},
}

func main() {
	guest := flag.String("guest", "", "Linux ARM64 sbx-guest binary")
	out := flag.String("out", "", "new directory for kernel and read-only disks")
	inputs := flag.String("inputs", "", "directory of staged resources instead of HTTPS downloads")
	flag.Parse()
	if *guest == "" || *out == "" || flag.NArg() != 0 {
		flag.Usage()
		os.Exit(2)
	}
	if err := assemble(*guest, *inputs, *out); err != nil {
		fmt.Fprintln(os.Stderr, "assemble system images:", err)
		os.Exit(1)
	}
}

func assemble(guestPath, inputs, out string) error {
	out = filepath.Clean(out)
	if _, err := os.Lstat(out); err == nil {
		return fmt.Errorf("%s already exists; choose a new output directory", out)
	} else if !os.IsNotExist(err) {
		return err
	}
	guest, err := readGuest(guestPath)
	if err != nil {
		return err
	}
	boot, err := os.ReadFile("images/vm/boot.sh")
	if err != nil {
		return err
	}
	inittab, err := os.ReadFile("images/vm/inittab")
	if err != nil {
		return err
	}
	data := make(map[string][]byte)
	for _, source := range resources {
		data[source.name], err = source.load(inputs)
		if err != nil {
			return fmt.Errorf("load %s: %w", source.name, err)
		}
	}
	kata, err := zstd.NewReader(bytes.NewReader(data["kata"]))
	if err != nil {
		return err
	}
	kernel, err := readMember(kata, "opt/kata/share/kata-containers/vmlinux-6.18.62-216", 19472896,
		"dbe1ff1bbc30e2771676a16a88eb397ad3e9884cba7c5b1db2bd576dc449fe40")
	kata.Close()
	if err != nil {
		return fmt.Errorf("extract ARM64 kernel: %w", err)
	}
	kit, err := gzip.NewReader(bytes.NewReader(data["buildkit"]))
	if err != nil {
		return err
	}
	worker, err := readMember(kit, "bin/buildkitd", 75653961,
		"06f6723f3bdb52888d35d50cff9bc5ca1a7306d25accad7d86d789efce2ae541")
	kit.Close()
	if err != nil {
		return fmt.Errorf("extract buildkitd: %w", err)
	}
	a := assets{alpine: data["alpine"], ubuntu: data["ubuntu"], guest: guest, runc: data["runc"], buildkitd: worker, boot: boot, inittab: inittab}
	parent := filepath.Dir(out)
	if err := os.MkdirAll(parent, 0755); err != nil {
		return err
	}
	stage, err := os.MkdirTemp(parent, ".system-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(stage)
	if err := os.WriteFile(filepath.Join(stage, "kernel"), kernel, 0600); err != nil {
		return err
	}
	if err := writeDisk(filepath.Join(stage, "runtime.ext4"), a.runtimeRoot); err != nil {
		return fmt.Errorf("runtime disk: %w", err)
	}
	if err := writeDisk(filepath.Join(stage, "builder.ext4"), a.builderRoot); err != nil {
		return fmt.Errorf("builder disk: %w", err)
	}
	for _, name := range []string{"kernel", "runtime.ext4", "builder.ext4"} {
		if err := os.Chmod(filepath.Join(stage, name), 0444); err != nil {
			return err
		}
	}
	return os.Rename(stage, out)
}

func writeDisk(name string, root func(*tar.Writer) error) error {
	disk, err := os.Create(name)
	if err != nil {
		return err
	}
	reader, writer := io.Pipe()
	done := make(chan error)
	go func() {
		err := tar2ext4.ConvertTarToExt4(reader, disk)
		reader.CloseWithError(err)
		done <- err
	}()
	archive := tar.NewWriter(writer)
	if err = root(archive); err == nil {
		err = archive.Close()
	}
	writer.CloseWithError(err)
	convertErr := <-done
	closeErr := disk.Close()
	if err != nil {
		return err
	}
	if convertErr != nil {
		return convertErr
	}
	return closeErr
}
