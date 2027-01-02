package state_test

import (
	"os"
	"path/filepath"
	"testing"

	"sbx/cmd/host/state"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func fixture(t *testing.T) (*state.Store, string) {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	s, err := state.Open(home)
	check(t, err)
	return s, home
}

func project(t *testing.T, s *state.Store, path string) state.Workspace {
	t.Helper()
	check(t, os.Mkdir(path, 0700))
	w, err := s.Resolve(path)
	check(t, err)
	return w
}

func TestPrivateRootSpelling(t *testing.T) {
	_, home := fixture(t)
	upper := filepath.Join(home, ".SBX")
	check(t, os.Rename(filepath.Join(home, ".sbx"), upper))
	s, err := state.Open(home)
	check(t, err)
	if canonical, err := os.Stat(filepath.Join(home, ".sbx")); err == nil {
		original, err := os.Stat(upper)
		check(t, err)
		if os.SameFile(canonical, original) {
			if _, err := s.Resolve(filepath.Join(upper, "runtime")); err == nil {
				t.Fatal("alternate spelling exposed private storage")
			}
		}
	}
}

func TestWorkspaceIdentity(t *testing.T) {
	s, home := fixture(t)
	path := filepath.Join(home, "Project")
	w := project(t, s, path)
	alias := filepath.Join(home, "alias")
	check(t, os.Symlink(path, alias))
	viaLink, err := s.Resolve(alias)
	check(t, err)
	if w.ID == "" || w.Path != path || w != viaLink {
		t.Fatalf("project identity: %+v via link %+v", w, viaLink)
	}
	if alias, err := s.Resolve(filepath.Join(home, "project")); err == nil && alias != w {
		t.Fatal("case alias split the workspace", alias)
	}
	for _, bad := range []string{"", home, filepath.Dir(home), filepath.Join(home, ".sbx"), filepath.Join(home, ".sbx/cache")} {
		if _, err := s.Resolve(bad); err == nil {
			t.Fatal("unsafe project accepted", bad)
		}
	}
	check(t, os.Rename(path, path+".moved"))
	moved, err := s.Resolve(path + ".moved")
	check(t, err)
	replaced := project(t, s, path)
	if moved.Directory != w.Directory || replaced.Directory == w.Directory || moved.ID == w.ID || replaced.ID == w.ID {
		t.Fatal("identity did not bind both path and directory")
	}
}
