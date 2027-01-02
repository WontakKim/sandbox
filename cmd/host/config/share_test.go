package config

import (
	"fmt"
	"testing"
)

func TestShareSyntax(t *testing.T) {
	s := parsed(t, `share: ['~/.tool/α file', /references, {source: /outside, target: ~/docs, writable: true}]`)
	if len(s.Share) != 3 || s.Share[0].Target != "/home/sandbox/.tool/α file" ||
		s.Share[0].Writable || s.Share[2].Target != "/home/sandbox/docs" || !s.Share[2].Writable {
		t.Fatal(s.Share)
	}
	for _, v := range []string{"~/a", "{}", "null", "[false]", "[{}]",
		"[{target: ~/a}]", "[{source: ~/a, mode: rw}]", "[{source: ~/a, target: ''}]",
		"[{source: ~/a, writable: 'false'}]", "[~/a, ~/a/b]", "[~/a/b, ~/a]",
		"[~/a, {source: ~/b, target: /home/sandbox/a}]", "[~/a, {source: ~/b, target: ~/a/b}]"} {
		reject(t, "share: "+v)
	}
	for _, p := range []string{"", "/", "~", "~/", "relative", "~name/x",
		"~/a/", "~//a", "~/./a", "~/../a", "//mnt/a", "/mnt/./a", "/mnt/a/../b",
		"~/a:rw", "~/a,ro", "~/a=b", `~/a\b`, "~/x ", "~/a\x00b", "~/a\nb",
		"~/$USER", "~/a*", "~/a?", "~/[ab]"} {
		reject(t, fmt.Sprintf("share: [{source: %q, target: /mnt/a}]", p), fmt.Sprintf("share: [{source: ~/a, target: %q}]", p))
	}
	for _, p := range []string{"/mnt", "/workspace/file", "/etc/a", "~/.sbx/state",
		"~/.ssh", "~/.claude", "~/.claude/skills/item", "~/.codex/auth.json",
		"~/.config", "~/.gitconfig", "~/.local/bin/x", "~/.bashrc"} {
		reject(t, fmt.Sprintf("share: [%q]", p))
	}
}
