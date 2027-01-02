package runtime

import "strings"

// UbuntuFiles selects e2fsprogs and its glibc loader from the same Ubuntu Base
// used by the builder. Alpine keeps its native musl loader for BusyBox.
func UbuntuFiles() map[string]string {
	files := make(map[string]string)
	for _, name := range []string{
		"etc/mke2fs.conf",
		"usr/sbin/mke2fs", "usr/sbin/mkfs.ext4", "usr/sbin/e2fsck", "usr/sbin/resize2fs",
		"usr/lib/ld-linux-aarch64.so.1",
		"usr/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
		"usr/lib/aarch64-linux-gnu/libc.so.6",
		"usr/lib/aarch64-linux-gnu/libblkid.so.1", "usr/lib/aarch64-linux-gnu/libblkid.so.1.1.0",
		"usr/lib/aarch64-linux-gnu/libcom_err.so.2", "usr/lib/aarch64-linux-gnu/libcom_err.so.2.1",
		"usr/lib/aarch64-linux-gnu/libe2p.so.2", "usr/lib/aarch64-linux-gnu/libe2p.so.2.3",
		"usr/lib/aarch64-linux-gnu/libext2fs.so.2", "usr/lib/aarch64-linux-gnu/libext2fs.so.2.4",
		"usr/lib/aarch64-linux-gnu/libuuid.so.1", "usr/lib/aarch64-linux-gnu/libuuid.so.1.3.0",
	} {
		files[name] = strings.TrimPrefix(name, "usr/")
	}
	return files
}
