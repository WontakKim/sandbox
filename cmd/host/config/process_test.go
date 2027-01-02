package config

import (
	"bytes"
	"maps"
	"os/exec"
	"slices"
	"strings"
	"testing"
)

func TestImportPerInvocation(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/.sbx/config.yaml", "env: [MASKED, TOKEN, KEY=first]")
	put(t, p.Path+"/.sbx/config.yaml", "env: [MASKED=, KEY=second=part, EMPTY, GIT_CONFIG_SYSTEM=]")
	plan := resolved(t, p)
	if !slices.Equal(plan.Imports(), []string{"EMPTY", "TOKEN"}) || plan.WantsGit(nil) {
		t.Fatal(plan.Imports())
	}
	for _, value := range []string{"one", "two"} {
		result, err := plan.Process(Input{Environment: map[string]string{"TOKEN": value, "EMPTY": "", "UNASKED": "private-marker"}, Color: true})
		must(t, err)
		if len(result.GitConfig) != 0 || !maps.Equal(result.Environment, map[string]string{"KEY": "second=part", "TOKEN": value, "EMPTY": "", "MASKED": "", "GIT_CONFIG_SYSTEM": "", "TERM": "xterm-256color"}) {
			t.Fatal(result)
		}
	}
	for _, env := range []map[string]string{nil, {"TOKEN": "private-marker\x00", "EMPTY": ""}, {"TOKEN": "\xff", "EMPTY": ""}} {
		if _, err := plan.Process(Input{Environment: env}); err == nil || strings.Contains(err.Error(), "private-marker") {
			t.Fatal(err)
		}
	}
	for _, text := range []string{"env: [NO_COLOR=]", "env: [TERM=custom]"} {
		put(t, p.Path+"/.sbx/config.yaml", text)
		put(t, p.Home+"/.sbx/config.yaml", "{}")
		result, err := resolved(t, p).Process(Input{Color: true})
		must(t, err)
		if result.Environment["TERM"] == "xterm-256color" {
			t.Fatal(text)
		}
	}
}

func TestMissingImportReportsEffectiveSource(t *testing.T) {
	p := fixture(t)
	for _, tc := range []struct{ global, project, source string }{{"TOKEN", "MODE=private-marker", "~/.sbx/config.yaml"}, {"TOKEN=private-marker", "TOKEN", ".sbx/config.yaml"}} {
		put(t, p.Home+"/.sbx/config.yaml", "env: ["+tc.global+"]")
		put(t, p.Path+"/.sbx/config.yaml", "env: ["+tc.project+"]")
		if _, err := resolved(t, p).Process(Input{}); err == nil || !strings.Contains(err.Error(), "TOKEN") ||
			!strings.Contains(err.Error(), "from "+tc.source) || strings.Contains(err.Error(), "private-marker") {
			t.Error(err)
		}
	}
}

func TestGitScopeAndEscaping(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/.gitconfig", "[include]\n path = "+p.Home+"/included\n[user]\n name = Original\n[alias]\n marker = private-marker\n")
	put(t, p.Home+"/included", "[user]\n email = private-marker@example.invalid\n")
	t.Setenv("GIT_CONFIG_GLOBAL", p.Home+"/included")
	plan := resolved(t, p)
	if !plan.WantsGit(nil) || plan.WantsGit(map[string]string{"GIT_CONFIG_SYSTEM": ""}) {
		t.Fatal("Git lookup scope")
	}
	for _, name := range []string{"Original", "Fresh"} {
		result, err := plan.Process(Input{})
		must(t, err)
		text := string(result.GitConfig)
		if !strings.Contains(text, name) || strings.Contains(text, "private-marker") || strings.Contains(text, "email") || !strings.Contains(text, "/etc/gitconfig") {
			t.Fatal(text)
		}
		put(t, p.Home+"/.gitconfig", "[user]\n name = Fresh\n")
	}
	put(t, p.Home+"/.gitconfig", "[private-marker")
	result, err := plan.Process(Input{})
	must(t, err)
	if len(result.GitConfig) != 0 {
		t.Fatal("partial Git defaults")
	}
	put(t, p.Path+"/.sbx/config.yaml", `git: {user: {name: "a\n[alias]\nfoo = \"command\"\\\t", email: "dev@example.invalid"}}`)
	plan = resolved(t, p)
	if plan.WantsGit(nil) {
		t.Fatal("configured identity read global Git")
	}
	result, err = plan.Process(Input{})
	must(t, err)
	git := exec.Command("/usr/bin/git", "config", "--no-includes", "--file", "-", "--get", "user.name")
	git.Env = []string{"HOME=" + p.Home, "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null"}
	git.Dir = "/"
	git.Stdin = bytes.NewReader(result.GitConfig)
	name, err := git.CombinedOutput()
	if err != nil {
		t.Fatalf("%v: %q", err, name)
	}
	if string(name) != "a\n[alias]\nfoo = \"command\"\\\t\n" {
		t.Fatalf("Git decoded %q", name)
	}
	result, err = plan.Process(Input{ImageEnv: map[string]string{"GIT_CONFIG_SYSTEM": ""}})
	must(t, err)
	if len(result.GitConfig) != 0 {
		t.Fatal("overwrote image Git")
	}
}

func TestSkipProcessInputs(t *testing.T) {
	p := fixture(t)
	put(t, p.Path+"/.sbx/config.yaml", "env: [TOKEN]\nssh: {forward_agent: true}")
	put(t, p.Home+"/.gitconfig", "[user]\n name = dev\n")
	r, err := p.Resolve(Options{}, restricted)
	must(t, err)
	n, err := p.Resolve(Options{NoConfig: true}, allow)
	must(t, err)
	for _, plan := range []*Plan{r, n} {
		if plan.WantsAgent() || plan.WantsGit(nil) || len(plan.Imports()) != 0 {
			t.Fatal("requested automatic inputs")
		}
		result, err := plan.Process(Input{Color: true})
		must(t, err)
		if len(result.GitConfig) > 0 || len(result.Environment) != 1 || result.Environment["TERM"] != "xterm-256color" {
			t.Fatal(result)
		}
	}
}
