package main

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"
)

func TestMain(m *testing.M) {
	// A private link to this executable runs the real entry point, including under -race.
	if filepath.Base(os.Args[0]) == "sbx" {
		main()
		return
	}
	os.Exit(m.Run())
}

func cli(t *testing.T, args ...string) *exec.Cmd {
	t.Helper()
	home := t.TempDir()
	binary := filepath.Join(home, "sbx")
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Link(self, binary); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
	t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, binary, args...)
	cmd.Dir = home
	cmd.Env = []string{"HOME=" + home, "PATH=" + home, "DO_NOT_SHARE=hidden", "GORACE=atexit_sleep_ms=0"}
	return cmd
}

func checkCLI(t *testing.T, cmd *exec.Cmd, code int) (string, string) {
	t.Helper()
	var out, diag bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &diag
	err := cmd.Run()
	if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != code {
		t.Fatalf("%v: %v, want exit %d; out=%q err=%q", cmd.Args[1:], err, code, out.String(), diag.String())
	}
	return out.String(), diag.String()
}

func TestHelpAndVersion(t *testing.T) {
	version, err := os.ReadFile("VERSION")
	if err != nil {
		t.Fatal(err)
	}
	for _, flag := range []string{"-v", "--version"} {
		out, diag := checkCLI(t, cli(t, flag), 0)
		if out != "sbx "+strings.TrimSpace(string(version))+"\n" || diag != "" {
			t.Fatalf("%q %q", out, diag)
		}
	}
	help := func(args ...string) string {
		t.Helper()
		out, diag := checkCLI(t, cli(t, args...), 0)
		if diag != "" {
			t.Fatalf("%v: unexpected stderr: %q", args, diag)
		}
		return out
	}
	global := help("--help")
	for _, term := range []string{"sbx run", "sbx shell", "sbx exec", "--image", "--isolated", "--no-config", "--workspace", "--forward", "--reverse", ".sbx/Containerfile", "localhost", "sbx cache remove", "sbx trust revoke", "--force", "unsaved"} {
		if !strings.Contains(global, term) {
			t.Errorf("global help missing %q", term)
		}
	}

	shell := strings.ToLower(help("shell", "--help"))
	if !strings.Contains(shell, "sbx shell") || !strings.Contains(shell, "bash") {
		t.Error("shell help must show how to start Bash with sbx shell")
	}

	cache := strings.ToLower(help("cache", "remove", "-h"))
	// The next line may start with prose such as "sbx removes its prepared cache".
	const imageOperand = `(\.|[a-z0-9][a-z0-9-]*|<[a-z][a-z0-9_-]*>)`
	usage := regexp.MustCompile(`\bsbx\s+cache\s+remove[ \t]+` + imageOperand + `\s`).FindStringIndex(cache)
	if usage == nil {
		t.Fatal("cache remove help must show a required image argument or .")
	}
	description := strings.Join(strings.Fields(cache[usage[1]:]), " ")
	description, _, _ = strings.Cut(description, "sbx cache ")
	action, _, hasPreparedCache := strings.Cut(description, "prepared cache")
	if !hasPreparedCache || !(strings.Contains(action, "remove") || strings.Contains(action, "delete")) {
		t.Errorf("cache remove help must describe removal of the prepared cache: %q", description)
	}
	hasImageRetentionNotice := strings.Contains(description, "images remain") || strings.Contains(description, "image remains") ||
		strings.Contains(description, "keeps packed image") || strings.Contains(description, "not remove packed image")
	if !hasImageRetentionNotice {
		t.Errorf("cache remove help must explain that packed images are kept: %q", description)
	}
}

func TestUsageError(t *testing.T) {
	for _, args := range [][]string{{"claude"}, {"run", "--prompt=secret"}, {"run", "-w", "--", "secret", "--help"}, {"exec", "--"}, {"stop", "--all", "-w", "."}, {"stop", "--force=yes"}} {
		cmd := cli(t, args...)
		sibling(t, cmd, "")
		out, diag := checkCLI(t, cmd, 2)
		if _, err := os.Stat(filepath.Join(cmd.Dir, "args")); !os.IsNotExist(err) {
			t.Fatalf("invalid command reached sbx-host: %v", err)
		}
		if args[0] == "stop" && strings.Contains(diag, "--image") {
			t.Errorf("stop should not recommend unsupported flags: %q", diag)
		}
		if out != "" || !strings.Contains(diag, "sbx") || !strings.Contains(diag, "--help") || strings.Contains(diag, "secret") {
			t.Fatalf("out=%q err=%q", out, diag)
		}
	}
}
