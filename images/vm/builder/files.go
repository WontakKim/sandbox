package builder

// AlpineFiles supplies BusyBox and public CA roots missing from Ubuntu Base.
// Ubuntu's /lib is a symlink to /usr/lib.
func AlpineFiles() map[string]string {
	return map[string]string{
		"bin/busybox":                       "opt/busybox",
		"lib/ld-musl-aarch64.so.1":          "usr/lib/ld-musl-aarch64.so.1",
		"lib/libc.musl-aarch64.so.1":        "usr/lib/libc.musl-aarch64.so.1",
		"etc/ssl/certs/ca-certificates.crt": "etc/ssl/certs/ca-certificates.crt",
	}
}
