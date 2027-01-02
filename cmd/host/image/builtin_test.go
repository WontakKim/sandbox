package image

import (
	"slices"
	"strings"
	"testing"
)

func builtinInstructions(recipe []byte) []string {
	text := strings.ReplaceAll(string(recipe), "\r\n", "\n")
	lines := strings.Split(strings.ReplaceAll(text, "\\\n", ""), "\n")
	for i, line := range lines {
		lines[i] = strings.TrimSpace(line)
	}
	return lines
}

func TestBuiltin(t *testing.T) {
	ubuntu, err := Builtin("ubuntu")
	if err != nil {
		t.Fatal(err)
	}
	if ubuntu.Parent() != "" || !slices.Equal(ubuntu.command, []string{"/bin/bash"}) || !slices.Contains(builtinInstructions(ubuntu.recipe), "FROM ubuntu:24.04") || ubuntu.downloadCA {
		t.Errorf("unexpected Ubuntu definition: %s", ubuntu.recipe)
	}
	for name, pin := range map[string][2]string{
		"claude": {"https://downloads.claude.ai/claude-code-releases/2.1.352/linux-arm64/claude", "c8cb45c2b0d99c8ff8c8d5c82bee3164a367da500de74635afb656278edf8588"},
		"codex":  {"https://releases.openai.com/codex/releases/0.179.0/codex-package-aarch64-unknown-linux-musl.tar.gz", "2e03124a73bd05e332fca1d82beccdcdc05890ec3629fba919aa4044bec7d179"},
		"pi":     {"https://github.com/earendil-works/pi/releases/download/v1.12.0/pi-linux-arm64.tar.gz", "5c3c02ebf6df79153b7dba9642b57f42868e00bc6439f43c258b80bb6ac270b7"},
	} {
		d, err := Builtin(name)
		if err != nil {
			t.Fatal(err)
		}
		if d.Parent() != "builtin/ubuntu" || !slices.Equal(d.command, []string{name}) || !d.downloadCA {
			t.Errorf("wrong builtin: %s", name)
		}
		const mount = "--mount=type=secret,id=sbx-download-ca"
		var downloads int
		for _, line := range builtinInstructions(d.recipe) {
			fields := strings.Fields(line)
			if len(fields) < 2 || fields[0] != "RUN" || fields[1] != mount {
				continue
			}
			downloads++
			// TestAgentDownloads exercises trust and checksum verification before installation.
			for _, part := range pin {
				if !strings.Contains(line, part) {
					t.Errorf("%s: missing %s in download", name, part)
				}
			}
		}
		if downloads != 1 {
			t.Errorf("%s: %d downloads", name, downloads)
		}
		if _, err := parseRecipe("global/dev", d.recipe); err == nil {
			t.Fatal("accepted secret in user recipe")
		}
		if _, err := parseRecipe("builtin/"+name, []byte(string(d.recipe)+"\nRUN "+mount+" true\n")); err == nil {
			t.Fatal("accepted second secret mount")
		}
	}
	if _, err := Builtin("../ubuntu"); err == nil {
		t.Fatal("accepted invalid builtin")
	}
}
