package image

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func temp(t *testing.T) string {
	t.Helper()
	p, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	check(t, os.Chmod(p, 0700))
	return p
}
func write(t *testing.T, path, data string) {
	t.Helper()
	check(t, os.MkdirAll(filepath.Dir(path), 0700))
	check(t, os.WriteFile(path, []byte(data), 0600))
}
func stat(t *testing.T, path string) os.FileInfo {
	t.Helper()
	info, err := os.Stat(path)
	check(t, err)
	return info
}

func TestCaptureWorkspace(t *testing.T) {
	project := temp(t)
	id := stat(t, project)
	capture := func() (*Definition, error) { return CaptureWorkspace(project, id, strings.Repeat("a", 64)) }
	d, err := capture()
	if err != nil || d != nil {
		t.Fatalf("no project definition: %+v %v", d, err)
	}
	file := project + "/.sbx/Containerfile"
	write(t, project+"/.sbx/config.yaml", "not for builder")
	check(t, os.Chmod(project+"/.sbx", 0775))
	d, err = capture()
	if err != nil || d != nil {
		t.Fatalf("settings only: %+v %v", d, err)
	}
	const recipe = "FROM sbx/ubuntu:latest\nCOPY data/input /dest\n"
	write(t, file, recipe)
	input := project + "/.sbx/data/input"
	write(t, input, "captured\x00")
	if _, err := capture(); err == nil {
		t.Fatal("group-writable recipe directory accepted")
	}
	check(t, os.Chmod(project+"/.sbx", 0700))
	if _, err := CaptureWorkspace(project, stat(t, temp(t)), strings.Repeat("a", 64)); err == nil {
		t.Fatal("wrong project identity accepted")
	}
	for _, invalid := range []string{"../outside", strings.Repeat("a", 12), strings.Repeat("G", 64)} {
		if _, err := CaptureWorkspace(project, id, invalid); err == nil {
			t.Errorf("unsafe or incomplete workspace id %q", invalid)
		}
	}
	d, err = capture()
	check(t, err)
	write(t, input, "modified")
	write(t, file, "FROM alpine")
	if d.Reference() != "workspace/"+strings.Repeat("a", 64) || d.Parent() != "builtin/ubuntu" || string(d.recipe) != recipe || len(d.files) != 1 || string(d.files["data/input"]) != "captured\x00" {
		t.Fatalf("incomplete snapshot: %+v", d)
	}
}

func TestCaptureBudget(t *testing.T) {
	project := temp(t)
	dir := project + "/.sbx/"
	write(t, dir+"Containerfile", "FROM alpine\nCOPY a /one\nCOPY b /two\n")
	write(t, dir+"a", "")
	write(t, dir+"b", "")
	reject := func() {
		t.Helper()
		if _, err := CaptureWorkspace(project, stat(t, project), strings.Repeat("a", 64)); err == nil || !strings.Contains(err.Error(), "limit") {
			t.Errorf("expected an input limit error; got %v", err)
		}
	}
	check(t, os.Truncate(dir+"a", 65<<20))
	reject()
	check(t, os.Truncate(dir+"a", 32<<20))
	check(t, os.Truncate(dir+"b", 32<<20))
	reject()
	check(t, os.Truncate(dir+"Containerfile", (1<<20)+1))
	reject()
}

func TestCaptureUnsafePath(t *testing.T) {
	for _, scope := range []string{"workspace", "global"} {
		t.Run(scope, func(t *testing.T) {
			root := temp(t) + "/private"
			dir := root + "/.sbx"
			if scope == "global" {
				dir = root + "/images/global/dev"
			}
			file := dir + "/Containerfile"
			input := dir + "/data/input"
			write(t, file, "FROM ubuntu\nCOPY data/input /opt/input\n")
			write(t, input, "allowed")
			id := stat(t, root)
			capture := func() (*Definition, error) {
				if scope == "global" {
					return CaptureNamed(root, "dev")
				}
				return CaptureWorkspace(root, id, strings.Repeat("a", 64))
			}
			d, err := capture()
			check(t, err)
			if string(d.files["data/input"]) != "allowed" {
				t.Fatal("missing input")
			}
			reject := func(path string) {
				t.Helper()
				if _, err := capture(); err == nil {
					t.Errorf("accepted unsafe path: %s", path)
				}
			}
			paths := []string{root, dir, file, dir + "/data", input}
			if scope == "global" {
				paths = append(paths, root+"/images", root+"/images/global")
			}
			for _, p := range paths {
				mode := stat(t, p).Mode()
				check(t, os.Chmod(p, mode|0020))
				reject(p)
				check(t, os.Chmod(p, mode))
				check(t, os.Rename(p, p+"-moved"))
				check(t, os.Symlink(p+"-moved", p))
				reject(p)
				check(t, os.Remove(p))
				check(t, os.Rename(p+"-moved", p))
			}
			peer := root + "/peer"
			for _, p := range []string{file, input} {
				check(t, os.Link(p, peer))
				reject("hardlinked " + p)
				check(t, os.Remove(peer))
			}
			check(t, os.Rename(input, dir+"/data/Input"))
			reject("wrong case")
			check(t, os.Remove(dir+"/data/Input"))
			reject("missing")
			check(t, unix.Mkfifo(input, 0600))
			reject("fifo")
		})
	}
}

func TestCaptureCatalog(t *testing.T) {
	root := temp(t)
	if _, err := CaptureNamed(".", "dev"); err == nil {
		t.Fatal("accepted relative root")
	}
	for _, name := range []string{"ubuntu", "claude", "pi", "codex", "images", "build", "ls", "ps", "shell", "cache", "run", "exec", "trust", "workspace", "workspace-" + strings.Repeat("a", 48), "stop", "sbx-staging", "Upper", "nodot.", "-a", "a-", strings.Repeat("a", 64), "α", "0", "java"} {
		write(t, root+"/images/global/"+name+"/Containerfile", "FROM alpine\n")
	}
	write(t, root+"/images/global/invalid/Containerfile", "FROM alpine\nCOPY missing /dest")
	named, err := CaptureNamed(root, "workspace")
	if err != nil || named.Reference() != "global/workspace" {
		t.Errorf("named workspace definition: %v, %v", named, err)
	}
	for _, name := range []string{"../escape", "upper", "unknown", "invalid"} {
		if _, err := CaptureNamed(root, name); err == nil {
			t.Errorf("accepted %s", name)
		}
	}
	defs, err := Catalog(root)
	if err == nil {
		t.Fatal("no inventory diagnostics for bad entries")
	}
	var refs []string
	for _, d := range defs {
		refs = append(refs, d.Reference())
	}
	slices.Sort(refs)
	if !slices.Equal(refs, []string{"builtin/claude", "builtin/codex", "builtin/pi", "builtin/ubuntu", "global/0", "global/java", "global/workspace", "global/workspace-" + strings.Repeat("a", 48)}) {
		t.Fatal(refs)
	}
}
