package storage_test

import (
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/storage"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestPrivateRoots(t *testing.T) {
	home, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	root, err := storage.Init(home)
	check(t, err)
	if root != filepath.Join(home, ".sbx") {
		t.Fatal(root)
	}
	for _, name := range []string{"state/locks", "state/workspaces", "state/operations", "state/trust", "runtime", "images", "cache/prepared", "cache/staging"} {
		info, err := os.Lstat(filepath.Join(root, name))
		check(t, err)
		if !info.IsDir() || info.Mode().Perm() != 0700 {
			t.Fatalf("%s: %v", name, info.Mode())
		}
	}
	_, err = storage.Init(home)
	check(t, err)
	for _, path := range []string{root, filepath.Join(root, "state"), filepath.Join(root, "state", "locks")} {
		check(t, os.Chmod(path, 0777))
		if _, err := storage.Init(home); err == nil {
			t.Fatal("unsafe mode accepted", path)
		}
		check(t, os.Chmod(path, 0700))
		check(t, os.Rename(path, path+".original"))
		check(t, os.Symlink(path+".original", path))
		if _, err := storage.Init(home); err == nil {
			t.Fatal("symlink accepted", path)
		}
		check(t, os.Remove(path))
		check(t, os.Rename(path+".original", path))
	}
	for _, invalid := range []string{"", ".", home + "/../other"} {
		if _, err := storage.Init(invalid); err == nil {
			t.Fatal("unsafe home accepted", invalid)
		}
	}
}
