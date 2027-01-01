package container

import (
	"os"
	"strings"
	"testing"

	"sbx/proto/guest"
)

func grants() []*guest.Mount {
	return []*guest.Mount{
		{Tag: "project", RelativePath: ".", Kind: guest.Mount_PROJECT, Writable: true, Target: "/workspace"},
		{Tag: "grants", RelativePath: "entry/config file", Kind: guest.Mount_DIRECTORY, Target: "/mnt/share 1"},
	}
}

func TestApprovedTargets(t *testing.T) {
	root := t.TempDir()
	if _, err := Bindings(root, grants()); err != nil {
		t.Fatal(err)
	}
	for _, change := range []func([]*guest.Mount){
		func(m []*guest.Mount) { m[1].Target = "/workspace/.sbx" },
		func(m []*guest.Mount) { m[0].Writable = false },
		func(m []*guest.Mount) { m[1].RelativePath = "../etc" },
		func(m []*guest.Mount) { m[1].Target = "/mnt/../etc" },
		func(m []*guest.Mount) { m[1].Tag = "../bad" },
		func(m []*guest.Mount) { m[1].Target = "/proc/self" },
	} {
		m := grants()
		change(m)
		if _, err := Bindings(root, m); err == nil {
			t.Fatal("accepted", m)
		}
	}
	nested := append(grants(), &guest.Mount{Tag: "three", Kind: guest.Mount_DIRECTORY, Target: "/mnt/share 1/nested"})
	if _, err := Bindings(root, nested); err == nil {
		t.Fatal("overlapping grants")
	}
	if err := os.Symlink("/workspace", root+"/mnt"); err != nil {
		t.Fatal(err)
	}
	if _, err := Bindings(root, grants()); err == nil {
		t.Fatal("target redirected")
	}
	alias := t.TempDir()
	if err := os.Symlink("/mnt/share 1", alias+"/shortcut"); err != nil {
		t.Fatal(err)
	}
	if _, err := Bindings(alias, grants()); err == nil {
		t.Fatal("implicit alias to approved share")
	}
}

func TestObservedMounts(t *testing.T) {
	b, err := Bindings(t.TempDir(), grants())
	if err != nil {
		t.Fatal(err)
	}
	table := `1 0 0:3 / / rw - overlay overlay rw
2 1 0:7 / /workspace rw,nodev,nosuid - virtiofs project rw
3 2 0:7 /.sbx /workspace/.sbx ro,nodev,nosuid - virtiofs project rw
4 1 0:8 /entry/config\040file /mnt/share\0401 ro,nodev,nosuid - virtiofs grants ro
`
	if err := VerifyMounts(table, b); err != nil {
		t.Fatal(err)
	}
	for from, to := range map[string]string{"/.sbx /": "/redirect /",
		"0:7 /.sbx":            "0:8 /.sbx",
		".sbx ro":              ".sbx rw",
		".sbx ro,nodev":        ".sbx ro,rw,nodev",
		".sbx ro,nodev,nosuid": ".sbx ro,nodev",
		"virtiofs grants":      "virtiofs other",
		"/entry/config":        "/entry/other",
		"workspace rw":         "workspace ro"} {
		if err := VerifyMounts(strings.Replace(table, from, to, 1), b); err == nil {
			t.Errorf("accepted %q -> %q", from, to)
		}
	}
	if err := VerifyMounts(table+"5 1 0:7 / /other rw - virtiofs project rw\n", b); err == nil {
		t.Fatal("extra virtiofs")
	}
}

func TestFileCapabilityBindings(t *testing.T) {
	for _, m := range []*guest.Mount{
		{Kind: guest.Mount_FILE, Tag: "parent", RelativePath: "private"},
		{Kind: guest.Mount_FILE, FileId: "cap", Tag: "directory"},
		{Kind: guest.Mount_FILE, FileId: "cap", RelativePath: "sibling"},
		{Kind: guest.Mount_FILE, FileId: "../other"},
		{Kind: guest.Mount_DIRECTORY, Tag: "directory", FileId: "cap"},
	} {
		m.Target = "/mnt/file"
		if _, err := Bindings(t.TempDir(), append(grants(), m)); err == nil {
			t.Errorf("accepted ambiguous file source %v", m)
		}
	}
	mounts := append(grants(), &guest.Mount{Kind: guest.Mount_FILE, FileId: "cap", Target: "/mnt/file"})
	bound, err := Bindings(t.TempDir(), mounts)
	if err != nil {
		t.Fatal(err)
	}
	table := `2 1 0:7 / /workspace rw,nodev,nosuid - virtiofs project rw
3 2 0:7 /.sbx /workspace/.sbx ro,nodev,nosuid - virtiofs project rw
4 1 0:8 /entry/config\040file /mnt/share\0401 ro,nodev,nosuid - virtiofs grants ro
5 1 0:9 /cap /mnt/file ro,nodev,nosuid - fuse.sbx-files sbx-files rw
`
	if err := VerifyMounts(table, bound); err != nil {
		t.Fatal(err)
	}
	for from, to := range map[string]string{
		"/cap":             "/sibling",
		"file ro":          "file rw",
		"file ro,nodev":    "file ro",
		"- fuse.sbx-files": "- virtiofs",
		"sbx-files rw":     "other rw",
		"virtiofs grants":  "fuse.sbx-files grants",
	} {
		if err := VerifyMounts(strings.Replace(table, from, to, 1), bound); err == nil {
			t.Errorf("accepted %s -> %s", from, to)
		}
	}
	if err := VerifyMounts(table+"6 1 0:9 / /mnt/all rw,nodev,nosuid - fuse.sbx-files sbx-files rw\n", bound); err == nil {
		t.Fatal("accepted exposed FUSE root")
	}
}

func TestWritableGrantCannotAliasProtectedSettings(t *testing.T) {
	for _, relative := range []string{".", ".sbx", ".sbx/config.yaml"} {
		m := grants()
		m[1].Tag = m[0].Tag
		m[1].RelativePath = relative
		m[1].Writable = true
		if _, err := Bindings(t.TempDir(), m); err == nil {
			t.Errorf("writable alias %q", relative)
		}
	}
}
