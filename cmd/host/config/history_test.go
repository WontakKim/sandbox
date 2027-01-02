package config

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
)

func TestOnlyApprovedProjectHistory(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/.sbx/config.yaml", "claude: {sessions: true}")
	plan := resolved(t, p)
	image := Image{Command: "/opt/bin/claude"}
	root := p.Home + "/.claude/projects"
	bucket := root + "/" + regexp.MustCompile(`[^a-zA-Z0-9]`).ReplaceAllString(p.Path, "-")
	_, err := plan.Authorize(Image{Command: "codex"}, "", allow)
	must(t, err)
	if _, err = plan.Authorize(image, "", nil); err == nil {
		t.Fatal("shared unapproved history")
	}
	if _, err = os.Lstat(root); !os.IsNotExist(err) {
		t.Fatal("created history before approval")
	}
	a, err := plan.Authorize(image, "", allow)
	must(t, err)
	if len(a.Mounts) != 1 {
		t.Fatal(a.Mounts)
	}
	g := a.Mounts[0]
	if !g.Writable || !g.Source.Directory || g.Source.Path != bucket || g.Target != "/home/sandbox/.claude/projects/-workspace" {
		t.Fatal(g)
	}
	info, err := os.Stat(bucket)
	must(t, err)
	if info.Mode().Perm() != 0700 {
		t.Fatal(info.Mode())
	}
	put(t, bucket+"/data.jsonl", "{\"cwd\":\"/workspace\"}\n")
	put(t, root+"/-other/log.jsonl", "{\"cwd\":\"private-marker\"}")
	must(t, a.Recheck())
	_, err = resolved(t, p).Authorize(image, "", nil)
	must(t, err)
	put(t, bucket+"/data.jsonl", "{}\n{\"cwd\":\"/private-marker\"}\n")
	if err = a.Recheck(); err == nil || strings.Contains(err.Error(), "private-marker") {
		t.Fatal(err)
	}
	must(t, os.Rename(bucket, bucket+"-old"))
	must(t, os.Mkdir(bucket, 0700))
	if _, err = resolved(t, p).Authorize(image, "", nil); err == nil {
		t.Fatal("replacement reused grant")
	}
	must(t, os.Symlink(p.Home, bucket+"/alias"))
	if _, err = resolved(t, p).Authorize(image, "", allow); err == nil {
		t.Fatal("linked history")
	}
}

func TestHistoryCollision(t *testing.T) {
	p := fixture(t)
	image := Image{Command: "claude"}
	put(t, p.Home+"/.sbx/config.yaml", "claude: {sessions: true}")
	for i, suffix := range []string{"api-ui", "api.ui"} {
		q := p
		q.Path = filepath.Join(p.Path, suffix)
		q.WorkspaceID = suffix
		must(t, os.Mkdir(q.Path, 0700))
		var st unix.Stat_t
		must(t, unix.Stat(q.Path, &st))
		q.Identity = Identity{Device: st.Dev, Inode: st.Ino}
		_, err := resolved(t, q).Authorize(image, "", allow)
		if i == 0 {
			must(t, err)
		} else if err == nil {
			t.Fatal("history bound to a different project")
		}
	}
}

func TestRejectUnsafeHistoryBeforeCreation(t *testing.T) {
	for _, kind := range []string{"alias", "parent", "overlap"} {
		t.Run(kind, func(t *testing.T) {
			p := fixture(t)
			root := p.Home + "/.claude"
			text := "claude: {sessions: true}"
			switch kind {
			case "alias":
				must(t, os.Symlink(p.Path, root))
			case "parent":
				must(t, os.Mkdir(root, 0700))
				must(t, os.Chmod(root, 0770))
			case "overlap":
				must(t, os.Mkdir(root, 0700))
				text += "\nshare: [{source: ~/.claude, target: /datasets}]"
			}
			put(t, p.Home+"/.sbx/config.yaml", text)
			if _, err := resolved(t, p).Authorize(Image{Command: "claude"}, "", allow); err == nil {
				t.Fatal("unsafe history")
			}
			if _, err := os.Stat(root + "/projects"); !os.IsNotExist(err) {
				t.Fatal("created inside unsafe source")
			}
		})
	}
}
