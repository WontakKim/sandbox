package config

import (
	"os"
	"slices"
	"testing"
)

func TestManagedToolSelection(t *testing.T) {
	p := fixture(t)
	h := p.Home
	local := p.Path + "/.sbx/config.yaml"
	for _, name := range []string{".ssh/known_hosts", ".ssh/id_test", ".claude/CLAUDE.md",
		".claude/settings.json", ".claude/.credentials.json", ".claude/rules/rule",
		".claude/agents/tool", ".claude/skills/review/SKILL.md", ".claude/skills/none/OTHER",
		".codex/AGENTS.md", ".codex/auth.json", ".agents/skills/manual/SKILL.md"} {
		put(t, h+"/"+name, "fixture")
	}
	check := func(command string, want ...string) {
		t.Helper()
		a, err := resolved(t, p).Authorize(Image{Command: command}, "", allow)
		must(t, err)
		var got []string
		for _, g := range a.Mounts {
			if g.Writable {
				t.Fatal(g)
			}
			got = append(got, g.Target)
		}
		for i := range want {
			want[i] = "/home/sandbox/" + want[i]
		}
		slices.Sort(want)
		slices.Sort(got)
		if !slices.Equal(got, want) {
			t.Fatalf("%s: %v, want %v", command, got, want)
		}
	}
	check("/opt/bin/claude", ".ssh/known_hosts", ".claude/CLAUDE.md", ".claude/rules", ".claude/agents", ".claude/skills/review")
	check("codex", ".ssh/known_hosts", ".codex/AGENTS.md", ".agents/skills/manual")
	check("pi", ".ssh/known_hosts")
	put(t, local, "ssh: {known_hosts: false}\nclaude: {skills: [], instructions: false, rules: false, agents: false, settings: true}")
	if _, err := resolved(t, p).Authorize(Image{Command: "claude"}, "", nil); err == nil {
		t.Fatal("settings credential not reviewed")
	}
	check("claude", ".claude/settings.json")
	check("bash")
	put(t, local, "share: [{source: ~/.ssh, target: /references}]")
	if _, err := resolved(t, p).Authorize(Image{Command: "bash"}, "", allow); err == nil {
		t.Fatal("share overlaps known_hosts")
	}
}

func TestOptionalAndRequiredToolInputs(t *testing.T) {
	p := fixture(t)
	local := p.Path + "/.sbx/config.yaml"
	claude := Image{Command: "claude"}
	a, err := resolved(t, p).Authorize(claude, "", allow)
	must(t, err)
	if len(a.Mounts) != 0 {
		t.Fatal(a)
	}
	for _, setting := range []string{"ssh: {known_hosts: true}", "claude: {instructions: true}",
		"claude: {agents: true}", "claude: {skills: [review]}", "claude: {skills: ['*']}"} {
		put(t, local, setting)
		if _, err := resolved(t, p).Authorize(claude, "", allow); err == nil {
			t.Fatal(setting)
		}
	}
	_, err = resolved(t, p).Authorize(Image{Command: "codex"}, "", allow)
	must(t, err)
	must(t, os.MkdirAll(p.Home+"/.ssh", 0700))
	must(t, os.Symlink("missing", p.Home+"/.ssh/known_hosts"))
	if _, err := resolved(t, p).Authorize(Image{Command: "codex"}, "", allow); err == nil {
		t.Fatal("broken optional link")
	}
}

func TestSkillDiscoveryAndMarkerScope(t *testing.T) {
	p := fixture(t)
	h := p.Home
	local := p.Path + "/.sbx/config.yaml"
	base := h + "/installed"
	root := h + "/.agents/skills"
	marker := base + "/SKILL.md"
	image := Image{Command: "codex"}
	must(t, os.MkdirAll(root, 0700))
	must(t, os.Symlink(base, root+"/review"))
	must(t, os.Symlink("missing", root+"/broken"))
	put(t, base+"/nested/doc", "ok")
	must(t, os.Symlink("nested/doc", marker))
	a, err := resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	if len(a.Mounts) != 1 || a.Mounts[0].Target != "/home/sandbox/.agents/skills/review" || a.Mounts[0].Source.Path != base {
		t.Fatal(a.Mounts)
	}
	for _, name := range []string{"broken", "REVIEW"} {
		put(t, local, "codex: {skills: ["+name+"]}")
		if _, err := resolved(t, p).Authorize(image, "", allow); err == nil {
			t.Fatal(name)
		}
	}
	put(t, local, "codex: {skills: [review]}")
	for _, target := range []string{"../installed/nested/doc", base + "/nested/doc", "missing", "SKILL.md"} {
		must(t, os.Remove(marker))
		must(t, os.Symlink(target, marker))
		if _, err := resolved(t, p).Authorize(image, "", allow); err == nil {
			t.Fatal(target)
		}
	}
	put(t, local, "{}")
	a, err = resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	if len(a.Mounts) > 0 {
		t.Fatal("followed looping marker")
	}
	must(t, os.Chmod(base, 0770))
	if _, err := resolved(t, p).Authorize(image, "", allow); err == nil {
		t.Fatal("unsafe skill ignored")
	}
}
