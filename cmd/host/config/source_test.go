package config

import (
	"os"
	"path/filepath"
	"slices"
	"testing"

	"golang.org/x/sys/unix"
)

func TestSourceHops(t *testing.T) {
	p := fixture(t)
	h := p.Home
	put(t, h+"/dir/name", "ok")
	must(t, os.Mkdir(h+"/hop", 0700))
	must(t, os.Symlink("hop/../dir", h+"/link"))
	a, err := p.source(h+"/link/name", readOnly)
	must(t, err)
	if a.Path != h+"/dir/name" || a.Directory {
		t.Fatal(a)
	}
	must(t, os.Rename(h+"/hop", h+"/old"))
	must(t, os.Mkdir(h+"/hop", 0700))
	b, err := p.source(h+"/link/name", readOnly)
	must(t, err)
	if a.Identity != b.Identity || slices.Equal(a.Route, b.Route) {
		t.Fatal("lost traversed directory")
	}
	if _, err = p.source(h+"/link/name", writable); err == nil {
		t.Fatal("writable alias")
	}
	must(t, os.Chmod(h+"/hop", 0770))
	if _, err = p.source(h+"/link/name", readOnly); err == nil {
		t.Fatal("unsafe intermediate hop")
	}
	must(t, os.Chmod(h+"/dir/name", 0400))
	if _, err = p.source(h+"/dir/name", writable); err == nil {
		t.Fatal("read-only file")
	}
	for i, target := range []string{"missing", "loop", p.Path + "/../home/dir/name", h + "/.sbx/../dir/name"} {
		put(t, h+"/.sbx/config.yaml", "{}")
		link := h + "/loop"
		must(t, os.Symlink(target, link))
		if _, err = p.source(link, readOnly); err == nil {
			t.Fatal(i)
		}
		must(t, os.Remove(link))
	}
	for _, name := range []string{p.Path, h, filepath.Dir(h), h + "/.sbx/config.yaml"} {
		if _, err = p.source(name, readOnly); err == nil {
			t.Fatal("protected source", name)
		}
	}
}

func TestTreeOwnershipAndLinks(t *testing.T) {
	p := fixture(t)
	dir := p.Home + "/docs"
	file := dir + "/nested/item"
	put(t, file, "ok")
	link := dir + "/link"
	must(t, os.Symlink("missing", link))
	tree, err := p.source(dir, readOnly)
	must(t, err)
	if !tree.Directory {
		t.Fatal("file instead of directory")
	}
	must(t, tree.scan(false))
	if tree.scan(true) == nil {
		t.Fatal("link in writable tree")
	}
	must(t, os.Remove(link))
	must(t, tree.scan(true))
	must(t, os.Link(file, link))
	if tree.scan(false) == nil {
		t.Fatal("hard-linked file")
	}
	must(t, os.Remove(link))
	must(t, unix.Mkfifo(link, 0600))
	if tree.scan(false) == nil {
		t.Fatal("fifo")
	}
	must(t, os.Remove(link))
	for _, name := range []string{file, dir + "/nested"} {
		must(t, os.Chmod(name, 0770))
		if tree.scan(false) == nil {
			t.Fatal("unsafe tree", name)
		}
		must(t, os.Chmod(name, 0700))
	}
	must(t, os.Rename(dir, dir+"-old"))
	put(t, file, "replacement")
	if tree.scan(false) == nil {
		t.Fatal("unchecked replacement")
	}
}
