package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestSnapshotTargets(t *testing.T) {
	root := t.TempDir()
	grants := []share{{"/mnt/project/index", "file", false}, {"/home/sandbox/cache", "directory", true}}
	check := func(previous map[string]string, allow bool) {
		t.Helper()
		if err := checkTargets(root, grants, previous); (err == nil) != allow {
			t.Fatalf("allowed=%t, err=%v", allow, err)
		}
	}
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.MkdirAll(root+"/mnt/project/sub", 0755))
	target := filepath.Join(root, "mnt/project/index")
	check(nil, true)
	must(os.WriteFile(target, nil, 0644))
	previous := map[string]string{grants[0].Destination: "file"}
	check(nil, false)
	check(previous, true)
	must(os.Symlink("/mnt/project/sub", root+"/shortcut"))
	must(os.Symlink("/shortcut/../index", root+"/alias"))
	check(previous, false)
	must(os.Remove(root + "/alias"))
	must(os.WriteFile(target, []byte("private"), 0644))
	check(previous, false)
	must(os.Remove(target))
	check(previous, false)
	must(os.Symlink("/workspace", root+"/home"))
	check(nil, false)
	must(os.Remove(root + "/home"))
	must(os.Symlink("/dev/null", root+"/etc"))
	check(nil, false)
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
