package container

import (
	"bytes"
	"errors"
	"os"
	"slices"
	"strings"
	"testing"

	"sbx/proto/guest"
)

func TestGitConfigLifetime(t *testing.T) {
	dir := t.TempDir()
	data := []byte("[include]\n path = /etc/gitconfig\n[user]\n name = Guest\n")
	r := &guest.Process{GitConfig: data, Args: []string{"git"}, Environment: map[string]string{"HOME": "/home/sandbox", "PATH": "/bin"}}
	p, err := Workload(User{UID: 32, GID: 42}, r, false)
	if err != nil {
		t.Fatal(err)
	}
	remove, err := InstallGit(dir, p, r)
	if err != nil {
		t.Fatal(err)
	}
	var name string
	for _, item := range p.Env {
		if value, ok := strings.CutPrefix(item, "GIT_CONFIG_SYSTEM="+GitDir+"/"); ok {
			name = value
		}
	}
	got, err := os.ReadFile(dir + "/" + name)
	if err != nil || !bytes.Equal(got, data) {
		t.Fatalf("git file: %v", err)
	}
	if err := remove(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir + "/" + name); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("system git config persisted")
	}
	r.Environment["GIT_CONFIG_SYSTEM"] = "/another"
	p, err = Workload(User{UID: 32, GID: 42}, r, false)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = InstallGit(dir, p, r); err == nil || !slices.Contains(p.Env, "GIT_CONFIG_SYSTEM=/another") {
		t.Fatal("accepted competing configs")
	}
}
