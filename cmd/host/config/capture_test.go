package config

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func put(t *testing.T, path, text string) {
	t.Helper()
	must(t, os.MkdirAll(filepath.Dir(path), 0700))
	must(t, os.WriteFile(path, []byte(text), 0600))
}

func fixture(t *testing.T) Project {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	must(t, err)
	home, project := root+"/home", root+"/project"
	must(t, os.Mkdir(home, 0700))
	must(t, os.Mkdir(project, 0700))
	var st unix.Stat_t
	must(t, unix.Stat(project, &st))
	return Project{Home: home, Path: project, WorkspaceID: "fixture", Identity: Identity{Device: st.Dev, Inode: st.Ino}}
}

func TestCaptureSettings(t *testing.T) {
	p := fixture(t)
	global, local := p.Home+"/.sbx/config.yaml", p.Path+"/.sbx/config.yaml"
	check := func(o Options, want string, recipe, cas bool) {
		t.Helper()
		c, err := p.capture(o, false)
		must(t, err)
		if c.Image != want || c.WorkspaceImage != recipe || c.TrustHostCAs != cas {
			t.Fatal(c.Image, c.WorkspaceImage, c.TrustHostCAs)
		}
	}
	check(Options{}, "ubuntu", false, true)
	put(t, global, "default_image: ruby")
	check(Options{}, "ruby", false, true)
	put(t, local, "default_image: codex\ntrust_host_cas: false")
	must(t, os.Chmod(local, 0644))
	check(Options{}, "codex", false, false)
	put(t, p.Path+"/.sbx/Containerfile", "FROM scratch")
	check(Options{}, "", true, false)
	check(Options{Image: "ubuntu"}, "ubuntu", false, false)
	put(t, local, "private-marker: invalid")
	if _, err := p.capture(Options{Image: "ubuntu"}, false); err == nil || strings.Contains(err.Error(), "private-marker") {
		t.Fatal(err)
	}
	check(Options{Build: true}, "", true, true)
	check(Options{NoConfig: true}, "ubuntu", false, false)
	check(Options{NoConfig: true, Image: "pi"}, "pi", false, false)
	put(t, global, "default_image: false")
	put(t, local, "default_image: ruby")
	if _, err := p.capture(Options{}, false); err == nil {
		t.Fatal("invalid masked global config")
	}
}

func TestUnsafeSettings(t *testing.T) {
	for _, base := range []string{"global", "project"} {
		for _, bad := range []string{"directory-link", "symlink", "hardlink", "fifo", "oversize"} {
			t.Run(base+bad, func(t *testing.T) {
				p := fixture(t)
				root := p.Home
				if base == "project" {
					root = p.Path
				}
				dir := root + "/.sbx"
				path := dir + "/config.yaml"
				must(t, os.Mkdir(dir, 0700))
				put(t, root+"/other", "{}")
				switch bad {
				case "directory-link":
					must(t, os.Rename(dir, dir+"-saved"))
					must(t, os.Symlink(dir+"-saved", dir))
				case "symlink":
					must(t, os.Symlink(root+"/other", path))
				case "hardlink":
					must(t, os.Link(root+"/other", path))
				case "fifo":
					must(t, unix.Mkfifo(path, 0600))
				case "oversize":
					put(t, path, "#"+strings.Repeat("x", 65536))
				}
				if _, err := p.capture(Options{}, false); err == nil {
					t.Fatal("unsafe settings")
				}
			})
		}
	}
	p := fixture(t)
	file := p.Home + "/.sbx/config.yaml"
	put(t, file, "{}")
	for _, mode := range []os.FileMode{0640, 0604, 0611, 0620} {
		must(t, os.Chmod(file, mode))
		if _, err := p.capture(Options{}, false); err == nil {
			t.Fatal(mode)
		}
	}
	must(t, os.Chmod(file, 0600))
	must(t, os.Chmod(p.Home+"/.sbx", 0770))
	if _, err := p.capture(Options{}, false); err == nil {
		t.Fatal("unsafe root")
	}
}
