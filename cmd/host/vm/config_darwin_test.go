package vm

import (
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/guest"
)

func TestBootAuthority(t *testing.T) {
	const run = "0123456789abcdef0123456789abcdef"
	disk := storage.Disk{Path: "/private/disk.ext4", Size: 32 << 20, ID: storage.FileID{Device: 1, Inode: 2}}
	policy := &network.Policy{Default: "deny", Forward: []uint16{3123}}
	record := &state.Record{Disk: disk, RunID: run}
	runtime := Config{Mode: guest.Mode_RUNTIME, RunID: run, Disk: disk, Kind: guest.Disk_NEW, Workspace: record, Policy: policy}
	builder := Config{Mode: guest.Mode_BUILDER, RunID: run, Disk: disk, Kind: guest.Disk_NEW}
	prep := Config{Mode: guest.Mode_PREPARATION, RunID: run, Disk: disk, Kind: guest.Disk_PARENT, Layers: "/private/layers"}
	for _, c := range []Config{runtime, builder, prep} {
		if err := c.validate(); err != nil {
			t.Fatalf("%s: %v", c.Mode, err)
		}
	}
	for name, chg := range map[string]func(*Config){
		"unknown":           func(c *Config) { c.Mode = 0 },
		"cmdline":           func(c *Config) { c.RunID += " init=/bin/sh" },
		"sealed":            func(c *Config) { c.Disk.ReadOnly = true },
		"unspecified":       func(c *Config) { c.Kind = 0 },
		"runtime parent":    func(c *Config) { c.Kind = guest.Disk_PARENT },
		"wrong owner":       func(c *Config) { c.RunID = "1123456789abcdef0123456789abcdef" },
		"previously booted": func(c *Config) { old := *record; old.BootID = "recorded"; c.Workspace = &old },
		"foreign disk":      func(c *Config) { c.Disk.ID.Inode++ },
		"missing policy":    func(c *Config) { c.Policy = nil },
		"runtime layers":    func(c *Config) { c.Layers = prep.Layers },
		"builder project":   func(c *Config) { *c = builder; c.Workspace = record },
		"builder policy":    func(c *Config) { *c = builder; c.Policy = policy },
		"builder layers":    func(c *Config) { *c = builder; c.Layers = prep.Layers },
		"builder parent":    func(c *Config) { *c = builder; c.Kind = guest.Disk_PARENT },
		"prep NIC":          func(c *Config) { *c = prep; c.Policy = policy },
		"prep project":      func(c *Config) { *c = prep; c.Workspace = record },
		"missing layers":    func(c *Config) { *c = prep; c.Layers = "" },
	} {
		t.Run(name, func(t *testing.T) {
			c := runtime
			chg(&c)
			if c.validate() == nil {
				t.Fatal("accepted disallowed boot inputs")
			}
		})
	}
}

func TestSystem(t *testing.T) {
	dir := privateDir(t)
	write := func(path string, offset int, magic string) {
		t.Helper()
		b := make([]byte, 4096)
		copy(b[offset:], magic)
		if err := os.WriteFile(path, b, 0444); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(path, 0444); err != nil {
			t.Fatal(err)
		}
	}
	kernel := filepath.Join(dir, "kernel")
	root := filepath.Join(dir, "runtime.ext4")
	builder := filepath.Join(dir, "builder.ext4")
	write(kernel, 56, "ARMd")
	write(root, 1080, "\x53\xef")
	c := Config{SystemDir: dir, Mode: guest.Mode_PREPARATION}
	expect := func(want string) {
		t.Helper()
		k, s, err := c.system()
		if want == "" {
			if err == nil {
				t.Fatal("accepted invalid system")
			}
			return
		}
		if err != nil || k != kernel || s != want {
			t.Fatalf("system %q, %q, %v; want %q", k, s, err, want)
		}
	}
	expect(root)
	c.Mode = guest.Mode_RUNTIME
	expect(root)
	c.Mode = guest.Mode_BUILDER
	expect("")
	if err := os.Symlink(root, builder); err != nil {
		t.Fatal(err)
	}
	expect("")
	if err := os.Remove(builder); err != nil {
		t.Fatal(err)
	}
	write(builder, 1080, "\x53\xef")
	expect(builder)
	if err := os.Chmod(builder, 0644); err != nil {
		t.Fatal(err)
	}
	expect("")
	if err := os.Remove(builder); err != nil {
		t.Fatal(err)
	}
	write(builder, 0, "not ext4")
	expect("")
	c.Mode = guest.Mode_RUNTIME
	if err := os.Remove(kernel); err != nil {
		t.Fatal(err)
	}
	write(kernel, 0, "not arm64")
	expect("")
}

func TestPrivateLayers(t *testing.T) {
	dir := privateDir(t)
	name := dir + "/0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
	file := func(path string) {
		t.Helper()
		if err := os.WriteFile(path, []byte("layer"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	file(name)
	if err := checkLayers(dir); err != nil {
		t.Fatal(err)
	}
	file(dir + "/unapproved")
	if checkLayers(dir) == nil {
		t.Fatal("shared unrelated contents")
	}
	if err := os.Remove(dir + "/unapproved"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(name, dir+"/1123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"); err != nil {
		t.Fatal(err)
	}
	if checkLayers(dir) == nil {
		t.Fatal("shared a link instead of a layer")
	}
}

func TestImageAuthority(t *testing.T) {
	dir := privateDir(t)
	images := dir + "/images"
	if err := os.Mkdir(images, 0700); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(images)
	if err != nil {
		t.Fatal(err)
	}
	r := state.Record{Disk: storage.Disk{Path: dir + "/disk.ext4"}, ImageDir: storage.Identity(info)}
	if path, err := imageDirectory(r); err != nil || path != images {
		t.Fatal("empty image directory rejected", path, err)
	}
	if err := os.WriteFile(images+"/unapproved", nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := imageDirectory(r); err == nil {
		t.Fatal("accepted untracked image contents")
	}
	if err := os.Rename(images, images+".original"); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(images, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := imageDirectory(r); err == nil {
		t.Fatal("accepted replaced image directory")
	}
}

func privateDir(t *testing.T) string {
	t.Helper()
	dir, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	return dir
}
