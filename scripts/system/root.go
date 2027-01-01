package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"fmt"
	"io"
	"io/fs"
	"strings"

	"sbx/images/vm/builder"
	"sbx/images/vm/runtime"
)

type assets struct {
	alpine, ubuntu, guest, runc, buildkitd, boot, inittab []byte
}

func (a assets) runtimeRoot(w *tar.Writer) error {
	if err := copyArchive(w, a.alpine, nil); err != nil {
		return err
	}
	if err := copyArchive(w, a.ubuntu, runtime.UbuntuFiles()); err != nil {
		return err
	}
	if err := w.WriteHeader(&tar.Header{Name: "etc/resolv.conf", Mode: 0644}); err != nil {
		return err
	}
	return a.addBoot(w)
}

func (a assets) builderRoot(w *tar.Writer) error {
	if err := copyArchive(w, a.ubuntu, nil); err != nil {
		return err
	}
	if err := copyArchive(w, a.alpine, builder.AlpineFiles()); err != nil {
		return err
	}
	for _, link := range []struct{ name, target string }{
		{"usr/sbin/init", "/opt/busybox"},
		{"usr/sbin/ip", "/opt/busybox"},
		{"etc/mtab", "/proc/mounts"},
	} {
		if err := w.WriteHeader(&tar.Header{Name: link.name, Typeflag: tar.TypeSymlink, Linkname: link.target, Mode: 0777}); err != nil {
			return err
		}
	}
	if err := addFile(w, "opt/buildkitd", 0755, a.buildkitd); err != nil {
		return err
	}
	return a.addBoot(w)
}

func addFile(w *tar.Writer, name string, mode int64, data []byte) error {
	if err := w.WriteHeader(&tar.Header{Name: name, Mode: mode, Size: int64(len(data))}); err != nil {
		return err
	}
	_, err := w.Write(data)
	return err
}

func (a assets) addBoot(w *tar.Writer) error {
	for _, file := range []struct {
		name string
		mode int64
		data []byte
	}{
		{"etc/inittab", 0644, a.inittab},
		{"opt/boot.sh", 0755, a.boot},
		{"opt/sbx-guest", 0755, a.guest},
		{"opt/runc", 0755, a.runc},
	} {
		if err := addFile(w, file.name, file.mode, file.data); err != nil {
			return err
		}
	}
	return nil
}

// Stream the rootfs to the image without resolving Linux links on the host.
// A non-nil selection maps required archive members to their guest paths.
func copyArchive(w *tar.Writer, data []byte, selection map[string]string) error {
	compressed, err := gzip.NewReader(bytes.NewReader(data))
	if err != nil {
		return err
	}
	defer compressed.Close()
	archive := tar.NewReader(compressed)
	for {
		h, err := archive.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		name := strings.TrimSuffix(strings.TrimPrefix(h.Name, "./"), "/")
		if name == "" || name == "." || name == "etc/inittab" {
			continue
		}
		if !fs.ValidPath(name) {
			return fmt.Errorf("invalid rootfs path %q", name)
		}
		if selection != nil {
			target, ok := selection[name]
			if !ok {
				continue
			}
			delete(selection, name)
			name = target
		}
		h.Name = name
		if err := w.WriteHeader(h); err != nil {
			return err
		}
		if _, err := io.Copy(w, archive); err != nil {
			return err
		}
	}
	for name := range selection {
		return fmt.Errorf("missing rootfs member %s", name)
	}
	return nil
}
