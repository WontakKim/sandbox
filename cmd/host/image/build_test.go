package image

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func global(t *testing.T, root, name, recipe string) *Definition {
	t.Helper()
	write(t, root+"/images/global/"+name+"/Containerfile", recipe)
	d, err := CaptureNamed(root, name)
	check(t, err)
	return d
}

func TestBuildIdentity(t *testing.T) {
	project := temp(t)
	id := stat(t, project)
	write(t, project+"/.sbx/input", "original")
	const recipe = "FROM sbx/ubuntu:latest\nCOPY input /dest\n"
	write(t, project+"/.sbx/Containerfile", recipe)
	get := func(workspace string) *Definition {
		d, err := CaptureWorkspace(project, id, sum([]byte(workspace)).Encoded())
		check(t, err)
		return d
	}
	d := get("first")
	base := sum([]byte("parent"))
	key := d.InputDigest(base)
	write(t, project+"/code.go", "ignored")
	write(t, project+"/.sbx/notes", "ignored too")
	if key != get("first").InputDigest(base) {
		t.Fatal("unrelated edit invalidated captured build")
	}
	if key == get("second").InputDigest(base) || key == d.InputDigest(sum([]byte("new parent"))) {
		t.Fatal("input digest missed reference or parent")
	}
	write(t, project+"/.sbx/input", "changed")
	if key == get("first").InputDigest(base) {
		t.Fatal("input digest missed changed content")
	}
	write(t, project+"/.sbx/Containerfile", recipe+"USER sandbox\n")
	if key == get("first").InputDigest(base) {
		t.Fatal("input digest missed changed recipe")
	}
	write(t, project+"/.sbx/input", "original")
	if key == get("first").InputDigest(base) {
		t.Fatal("recipe did not invalidate build")
	}
}

func TestBuildParent(t *testing.T) {
	root, f, idx := seeded(t)
	s, err := Open(root)
	check(t, err)
	other := put(t, f.dir, "text/plain", []byte("unrelated"))
	d, err := Builtin("codex")
	check(t, err)
	b, err := s.Select(t.Context(), d)
	check(t, err)
	defer b.Close()
	operation := temp(t)
	stage, err := b.Stage(operation, []byte("authorized roots"))
	check(t, err)
	if stage.ParentName != "ubuntu" || stage.ParentDigest != idx.Manifests[0].Digest || string(stage.DownloadCA) != "authorized roots" {
		t.Fatal("wrong managed inputs")
	}
	for _, id := range []string{string(stage.ParentDigest), string(f.manifest.Config.Digest), string(f.manifest.Layers[0].Digest)} {
		for _, dir := range []string{"parent", "output"} {
			name := "/blobs/sha256/" + strings.TrimPrefix(id, "sha256:")
			copy := operation + "/" + dir + name
			data, err := os.ReadFile(copy)
			check(t, err)
			if string(sum(data)) != id || os.SameFile(stat(t, copy), stat(t, f.dir+name)) {
				t.Fatal("missing private clone", copy)
			}
		}
	}
	if _, err := stage.Parent.Info(t.Context(), other.Digest); err == nil {
		t.Fatal("exposed unrelated parent")
	}
	if _, err := stage.Output.Info(t.Context(), other.Digest); err == nil {
		t.Fatal("exposed unrelated output")
	}
	if _, err := stage.Output.Info(t.Context(), f.manifest.Layers[0].Digest); err != nil {
		t.Fatal(err)
	}
}

func TestStageRequiresPrivateDirectory(t *testing.T) {
	s, err := Open(temp(t))
	check(t, err)
	d, err := Builtin("ubuntu")
	check(t, err)
	b, err := s.Select(t.Context(), d)
	check(t, err)
	defer b.Close()
	for _, mode := range []os.FileMode{0750, 0705} {
		operation := temp(t)
		check(t, os.Chmod(operation, mode))
		if _, err := b.Stage(operation, nil); err == nil {
			t.Fatalf("accepted staging directory mode %04o", mode)
		}
		entries, err := os.ReadDir(operation)
		check(t, err)
		if len(entries) != 0 {
			t.Fatalf("wrote inputs before rejecting mode %04o: %v", mode, entries)
		}
		check(t, os.Chmod(operation, 0700))
		_, err = b.Stage(operation, nil)
		check(t, err)
	}
}

func TestBuildInputs(t *testing.T) {
	root := temp(t)
	s, err := Open(root)
	check(t, err)
	listed, err := s.List(t.Context())
	check(t, err)
	if len(listed) != 0 {
		t.Fatal(listed)
	}
	if _, err := os.Stat(root + "/images"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("listing initialized empty store")
	}
	const recipe = "FROM alpine\nCOPY bin/tool /bin/tool\n"
	dir := root + "/images/global/dev"
	write(t, dir+"/bin/tool", "allowed")
	write(t, dir+"/secret", "excluded")
	d := global(t, root, "dev", recipe)
	write(t, dir+"/Containerfile", "FROM replacement")
	write(t, dir+"/bin/tool", "changed")
	b, err := s.Select(t.Context(), d)
	check(t, err)
	defer b.Close()
	if b.Current != nil {
		t.Fatal("reused missing image")
	}
	operation := temp(t)
	stage, err := b.Stage(operation, []byte("not authorized for custom builds"))
	check(t, err)
	if stage.Parent != nil || stage.ParentName != "" || len(stage.DownloadCA) != 0 || stage.Output == nil {
		t.Fatal("unexpected build grants")
	}
	var files []string
	check(t, filepath.WalkDir(stage.ContextDir, func(p string, e os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if !e.IsDir() {
			files = append(files, strings.TrimPrefix(p, stage.ContextDir+"/"))
		}
		return nil
	}))
	if !slices.Equal(files, []string{"Containerfile", "bin/tool"}) {
		t.Fatal(files)
	}
	for name, want := range map[string]string{"Containerfile": recipe, "bin/tool": "allowed"} {
		got, err := os.ReadFile(stage.ContextDir + "/" + name)
		check(t, err)
		if !bytes.Equal(got, []byte(want)) {
			t.Errorf("%s changed", name)
		}
	}
	if stat(t, stage.ContextDir+"/bin/tool").Mode().Perm() != 0644 {
		t.Fatal("COPY mode must be 0644")
	}
	if _, err := b.Stage(operation, nil); err == nil {
		t.Fatal("reused non-empty staging")
	}
	ubuntu, err := Builtin("ubuntu")
	check(t, err)
	base, err := s.Select(t.Context(), ubuntu)
	check(t, err)
	defer base.Close()
	baseStage, err := base.Stage(temp(t), []byte("roots"))
	check(t, err)
	if len(baseStage.DownloadCA) != 0 {
		t.Fatal("Ubuntu received download credentials")
	}
	for _, name := range []string{"ubuntu", "java", "dev"} {
		child := global(t, root, "dev", "FROM sbx/"+name+":latest")
		if _, err := s.Select(t.Context(), child); err == nil {
			t.Errorf("selected missing parent %s", name)
		}
	}
}
