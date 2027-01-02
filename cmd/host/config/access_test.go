package config

import (
	"os"
	"testing"
)

func TestHostShareApprovals(t *testing.T) {
	p := fixture(t)
	local := p.Path + "/.sbx/config.yaml"
	h := p.Home
	put(t, h+"/src/doc", "content")
	must(t, os.Symlink("src/doc", h+"/doc"))
	put(t, h+"/.sbx/config.yaml", "share: [~/overridden]")
	put(t, local, "share: [~/doc]")
	image := Image{Command: "/bin/bash"}
	plan := resolved(t, p)
	if _, err := plan.Authorize(image, "", nil); err == nil {
		t.Fatal("unapproved share")
	}
	review := func(r Review) (Decision, error) {
		if len(r.Grants) != 1 || r.Grants[0].Source.Path != h+"/src/doc" || r.Grants[0].Target != "/home/sandbox/doc" || r.Grants[0].Writable {
			t.Fatal(r)
		}
		return Approve, nil
	}
	access, err := plan.Authorize(image, "", review)
	must(t, err)
	if len(access.Mounts) != 1 || access.Mounts[0].Source.Path != h+"/src/doc" || access.Mounts[0].Target != "/home/sandbox/doc" {
		t.Fatal(access.Mounts)
	}
	put(t, h+"/src/doc", "ordinary edit")
	must(t, access.Recheck())
	_, err = resolved(t, p).Authorize(image, "", nil)
	must(t, err)
	must(t, os.Rename(h+"/doc", h+"/old-link"))
	must(t, os.Symlink("src/doc", h+"/doc"))
	if access.Recheck() == nil {
		t.Fatal("route changed")
	}
	if _, err := resolved(t, p).Authorize(image, "", nil); err == nil {
		t.Fatal("link replacement not reviewed")
	}
	put(t, local, "share: [{source: ~/src/doc, target: /references}]")
	_, err = resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	put(t, local, "share: [{source: ~/src/doc, target: /references, writable: true}]")
	if _, err := resolved(t, p).Authorize(image, "", nil); err == nil {
		t.Fatal("write upgrade not reviewed")
	}
	_, err = resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	put(t, local, "share: [{source: ~/src/doc, target: /datasets, writable: true}]")
	if _, err := resolved(t, p).Authorize(image, "", nil); err == nil {
		t.Fatal("different target not reviewed")
	}
	_, err = resolved(t, p).Authorize(image, "", func(r Review) (Decision, error) {
		must(t, os.Rename(h+"/src/doc", h+"/old"))
		put(t, h+"/src/doc", "replacement")
		return Approve, nil
	})
	if err == nil {
		t.Fatal("accepted source replacement during approval")
	}
	if _, err := resolved(t, p).Authorize(image, "", nil); err == nil {
		t.Fatal("replacement retained the grant")
	}
}

func TestShareConflicts(t *testing.T) {
	p := fixture(t)
	h := p.Home
	local := p.Path + "/.sbx/config.yaml"
	put(t, h+"/dir/a", "ok")
	put(t, h+"/dir/b", "ok")
	must(t, os.Symlink("dir/a", h+"/alias"))
	for _, entries := range []string{"~/dir, ~/alias", "~/alias, ~/dir", "~/alias, ~/dir/a", "~/dir/a, {source: ~/dir/b, writable: true}", "~/dir, ~/missing"} {
		put(t, local, "share: ["+entries+"]")
		if _, err := resolved(t, p).Authorize(Image{Command: "bash"}, "", allow); err == nil {
			t.Error(entries)
		}
	}
	put(t, local, "share: [{source: ~/dir, target: /mnt/tools}]")
	for _, image := range []Image{{Command: "/mnt/tools/bin"},
		{Command: "bash", Environment: map[string]string{"PATH": "/usr/bin:/mnt/tools"}},
		{Command: "bash", Environment: map[string]string{"LD_PRELOAD": "/lib/a //mnt/tools/b"}},
		{Command: "bash", Environment: map[string]string{"LD_LIBRARY_PATH": "/lib;../mnt/tools"}},
		{Command: "bash", Environment: map[string]string{"NODE_PATH": "/mnt"}}} {
		if _, err := resolved(t, p).Authorize(image, "", allow); err == nil {
			t.Error(image)
		}
	}
	image := Image{Command: "bash", Environment: map[string]string{"PATH": "/mnt/tools-other"}}
	a, err := resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	if a.CheckEnvironment(map[string]string{"PYTHONPATH": "../mnt/tools"}) == nil {
		t.Fatal("imported search path bypassed protection")
	}
	must(t, os.Chmod(h+"/dir/b", 0666))
	if a.Recheck() == nil {
		t.Fatal("permissions changed")
	}
}

func TestLiteralGrantRoute(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/docs/a", "ok")
	must(t, os.Symlink("docs", p.Home+"/alias"))
	put(t, p.Path+"/.sbx/config.yaml", "share: [~/alias]")
	a, err := resolved(t, p).Authorize(Image{Command: "bash"}, "", allow)
	must(t, err)
	g := a.Mounts[0]
	if g.Source.Literal != p.Home+"/alias" || g.Source.Path != p.Home+"/docs" || g.Kind != "share" || !g.Source.Directory {
		t.Fatal(g)
	}
}
