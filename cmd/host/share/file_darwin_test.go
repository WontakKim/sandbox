package share

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/config"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func grant(t *testing.T, writable bool) config.Grant {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	path := root + "/private"
	check(t, os.WriteFile(path, []byte("first"), 0600))
	var st unix.Stat_t
	check(t, unix.Stat(path, &st))
	return config.Grant{Writable: writable, Source: config.Source{Path: path, Identity: config.Identity{Device: st.Dev, Inode: st.Ino}}}
}

func TestPinOnlyApprovedRegularFile(t *testing.T) {
	for name, change := range map[string]func(*testing.T, *config.Grant){
		"different device": func(t *testing.T, g *config.Grant) { g.Source.Identity.Device++ },
		"different inode":  func(t *testing.T, g *config.Grant) { g.Source.Identity.Inode++ },
		"another link":     func(t *testing.T, g *config.Grant) { check(t, os.Link(g.Source.Path, g.Source.Path+"-extra")) },
		"same file through symlink": func(t *testing.T, g *config.Grant) {
			check(t, os.Symlink(g.Source.Path, g.Source.Path+"-link"))
			g.Source.Path += "-link"
		},
		"unsafe permissions":    func(t *testing.T, g *config.Grant) { check(t, os.Chmod(g.Source.Path, 0620)) },
		"write permission lost": func(t *testing.T, g *config.Grant) { check(t, os.Chmod(g.Source.Path, 0400)) },
		"pipe": func(t *testing.T, g *config.Grant) {
			p := g.Source.Path + "-pipe"
			check(t, unix.Mkfifo(p, 0600))
			var st unix.Stat_t
			check(t, unix.Stat(p, &st))
			g.Source.Path = p
			g.Source.Identity.Inode = st.Ino
		},
	} {
		t.Run(name, func(t *testing.T) {
			g := grant(t, true)
			change(t, &g)
			if f, err := pin(g); err == nil {
				f.Close()
				t.Fatal("accepted changed source")
			} else if strings.Contains(err.Error(), g.Source.Path) {
				t.Fatal("leaked Host path")
			}
		})
	}
	for _, writable := range []bool{false, true} {
		g := grant(t, writable)
		f, err := pin(g)
		check(t, err)
		defer f.Close()
		_, err = f.WriteAt([]byte("a"), 0)
		if (err == nil) != writable {
			t.Fatal("descriptor access differs from grant", err)
		}
	}
}
