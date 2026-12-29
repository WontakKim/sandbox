package main

import (
	"maps"
	"os"
	"path/filepath"
	"testing"

	"golang.org/x/sys/unix"
)

func requireTargetSetup(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestSnapshotReaddedTargets(t *testing.T) {
	root := t.TempDir()
	const hosts = "/home/sandbox/.ssh/known_hosts"
	const projects = "/home/sandbox/.claude/projects/-workspace"
	grants := []share{{"/mnt/index", "file", false}, {hosts, "file", false}, {projects, "directory", true}}
	for _, grant := range grants {
		requireTargetSetup(t, os.MkdirAll(filepath.Dir(root+grant.Destination), 0700))
	}
	if err := checkTargets(root, grants, map[string]string{}); err != nil {
		t.Fatal(err)
	}
	requireTargetSetup(t, os.WriteFile(root+"/mnt/index", nil, 0644))
	requireTargetSetup(t, os.WriteFile(root+hosts, nil, 0644))
	requireTargetSetup(t, os.Mkdir(root+projects, 0755))
	requireTargetSetup(t, os.WriteFile(root+"/mnt/retired", []byte("guest data"), 0600))
	previous := map[string]string{"/mnt/index": "file", hosts: "file", projects: "directory", "/mnt/retired": "file"}
	for _, grant := range grants {
		partial := maps.Clone(previous)
		delete(partial, grant.Destination)
		if err := checkTargets(root, grants, partial); err == nil {
			t.Fatalf("accepted unrecorded placeholder %s", grant.Destination)
		}
	}

	original := maps.Clone(previous)
	if err := checkTargets(root, nil, previous); err != nil {
		t.Fatal(err)
	}
	grants[0].Writable = true
	grants = append(grants, share{"/references", "directory", false})
	if err := checkTargets(root, grants, previous); err != nil {
		t.Fatal(err)
	}
	if !maps.Equal(previous, original) {
		t.Fatalf("validation changed mount history: %v", previous)
	}
}

func TestSnapshotTargets(t *testing.T) {
	root := t.TempDir()
	grants := []share{{"/mnt/project/index", "file", false}, {"/home/sandbox/cache", "directory", true}}
	check := func(previous map[string]string, allow bool) {
		t.Helper()
		if err := checkTargets(root, grants, previous); (err == nil) != allow {
			t.Fatalf("allowed=%t, err=%v", allow, err)
		}
	}
	requireTargetSetup(t, os.MkdirAll(root+"/mnt/project/sub", 0755))
	target := filepath.Join(root, "mnt/project/index")
	check(nil, true)
	requireTargetSetup(t, os.WriteFile(target, nil, 0644))
	previous := map[string]string{grants[0].Destination: "file"}
	check(nil, false)
	check(previous, true)
	check(map[string]string{grants[0].Destination: "directory"}, false)
	requireTargetSetup(t, os.Link(target, root+"/hardlink"))
	check(previous, false)
	requireTargetSetup(t, os.Remove(root+"/hardlink"))
	requireTargetSetup(t, os.Symlink("/usr/bin", root+"/shortcut"))
	requireTargetSetup(t, os.Symlink("/shortcut/../index", root+"/alias"))
	check(previous, true)
	requireTargetSetup(t, os.Remove(root+"/shortcut"))
	requireTargetSetup(t, os.Symlink("/mnt/project/sub", root+"/shortcut"))
	check(previous, false)
	requireTargetSetup(t, os.Remove(root+"/alias"))
	check(previous, true)
	requireTargetSetup(t, os.WriteFile(target, []byte("private"), 0644))
	check(previous, false)
	if data, err := os.ReadFile(target); err != nil || string(data) != "private" {
		t.Fatalf("rejected target contents: %q, %v", data, err)
	}
	requireTargetSetup(t, os.Remove(target))
	check(previous, false)
	requireTargetSetup(t, os.Mkdir(target, 0755))
	check(previous, false)
	requireTargetSetup(t, os.Remove(target))
	requireTargetSetup(t, os.Symlink("/workspace", root+"/home"))
	check(nil, false)
	requireTargetSetup(t, os.Remove(root+"/home"))
	requireTargetSetup(t, os.Symlink("/dev/null", root+"/etc"))
	check(nil, false)
}

func TestSnapshotDirectoryContents(t *testing.T) {
	root := t.TempDir()
	const directory = "/mnt/data"
	const pipe = directory + "/pipe"
	grants := []share{{directory, "directory", true}}
	previous := map[string]string{directory: "directory"}
	reject := func(grants []share, previous map[string]string) {
		t.Helper()
		if err := checkTargets(root, grants, previous); err == nil {
			t.Fatalf("accepted unsafe target %s", grants[0].Destination)
		}
	}
	reject(grants, previous)
	requireTargetSetup(t, os.Mkdir(root+"/mnt", 0755))
	requireTargetSetup(t, os.WriteFile(root+directory, nil, 0644))
	reject(grants, previous)
	requireTargetSetup(t, os.Remove(root+directory))
	requireTargetSetup(t, os.Mkdir(root+directory, 0755))
	if err := checkTargets(root, grants, previous); err != nil {
		t.Fatal(err)
	}
	unrelated := map[string]string{"/mnt/retired": "file"}
	requireTargetSetup(t, os.WriteFile(root+directory+"/item", nil, 0644))
	reject(grants, previous)
	reject(grants, unrelated)
	requireTargetSetup(t, os.Remove(root+directory+"/item"))

	requireTargetSetup(t, os.WriteFile(root+"/proof", []byte("guest data"), 0600))
	requireTargetSetup(t, unix.Mkfifo(root+pipe, 0600))
	reject(grants, previous)
	file := []share{{pipe, "file", false}}
	reject(file, unrelated)
	reject(file, map[string]string{pipe: "file"})
	if info, err := os.Lstat(root + pipe); err != nil || info.Mode()&os.ModeNamedPipe == 0 {
		t.Fatalf("rejection changed the FIFO: %v, %v", info, err)
	}
	if data, err := os.ReadFile(root + "/proof"); err != nil || string(data) != "guest data" {
		t.Fatalf("rejection changed unrelated data: %q, %v", data, err)
	}
}

func TestSnapshotPlaceholderMetadata(t *testing.T) {
	root := t.TempDir()
	target := root + "/datasets"
	grants := []share{{"/datasets", "directory", true}}
	previous := map[string]string{"/datasets": "directory"}
	requireTargetSetup(t, os.Mkdir(target, 0755))
	for _, mode := range []os.FileMode{0775, 0757, os.ModeSetuid | 0755, os.ModeSticky | 0755} {
		requireTargetSetup(t, os.Chmod(target, mode))
		if err := checkTargets(root, grants, previous); err == nil {
			t.Fatalf("accepted placeholder mode %v", mode)
		}
		if info, err := os.Lstat(target); err != nil || info.Mode() != os.ModeDir|mode {
			t.Fatalf("expected placeholder mode %v, got %v, %v", mode, info, err)
		}
	}
	requireTargetSetup(t, os.Chmod(target, 0755))
	if err := checkTargets(root, grants, previous); err != nil {
		t.Fatal(err)
	}
	requireTargetSetup(t, unix.Setxattr(target, "user.notes", []byte("guest data"), 0))
	if err := checkTargets(root, grants, previous); err == nil {
		t.Fatal("accepted placeholder with guest metadata")
	}
	var value [32]byte
	if n, err := unix.Getxattr(target, "user.notes", value[:]); err != nil || string(value[:n]) != "guest data" {
		t.Fatalf("rejection changed guest metadata: %q, %v", value, err)
	}
}

func TestSnapshotTargetPaths(t *testing.T) {
	root := t.TempDir()
	grants := []share{{"/mnt/project/index", "file", false}, {"/datasets", "directory", true}}
	previous := map[string]string{"/mnt/retired": "file"}
	requireTargetSetup(t, os.Mkdir(root+"/mnt", 0755))
	for _, mode := range []os.FileMode{0775, 0757} {
		requireTargetSetup(t, os.Chmod(root+"/mnt", mode))
		if err := checkTargets(root, grants, previous); err == nil {
			t.Fatalf("accepted writable parent %v", mode)
		}
	}
	requireTargetSetup(t, os.Chmod(root+"/mnt", 0755))
	requireTargetSetup(t, os.WriteFile(root+"/mnt/project", nil, 0644))
	if err := checkTargets(root, grants, previous); err == nil {
		t.Fatal("accepted a file as a parent directory")
	}
	requireTargetSetup(t, os.Remove(root+"/mnt/project"))
	requireTargetSetup(t, os.MkdirAll(root+"/home/sandbox", 0700))
	requireTargetSetup(t, os.Symlink("usr/bin", root+"/bin"))
	requireTargetSetup(t, os.Symlink("/", root+"/via-root"))
	if err := checkTargets(root, grants, previous); err != nil {
		t.Fatal(err)
	}
	for _, link := range [][2]string{
		{"/mnt/project", "/workspace"}, {"/workspace", "elsewhere"}, {"/datasets", "elsewhere"},
		{"/mnt/retired", "project/index"}, {"/home/sandbox/.bashrc", "../../mnt/project/index"},
		{"/tool", "/mnt/project"}, {"/config", "/datasets/item"}, {"/.profile", "/via-root/mnt/project/index"},
	} {
		name := root + link[0]
		requireTargetSetup(t, os.Symlink(link[1], name))
		if err := checkTargets(root, grants, previous); err == nil {
			t.Fatalf("accepted redirect or alias %v", link)
		}
		if target, err := os.Readlink(name); err != nil || target != link[1] {
			t.Fatalf("rejection changed link %v: %q, %v", link, target, err)
		}
		requireTargetSetup(t, os.Remove(name))
	}
}

func TestSandboxIdentity(t *testing.T) {
	line := "sandbox:x:1081:1082::/home/sandbox:/bin/bash\n"
	u, g, err := sandboxID("root:x:0:0::/root:/bin/bash\n" + line)
	if err != nil || u != 1081 || g != 1082 {
		t.Fatal(u, g, err)
	}
	for _, passwd := range []string{line + line, "sandbox:x:0:1081::/home/sandbox:/bin/sh", "sandbox:x:1081:0::/home/sandbox:/bin/sh", ""} {
		if _, _, err := sandboxID(passwd); err == nil {
			t.Fatal("accepted missing, ambiguous or privileged user")
		}
	}
}
