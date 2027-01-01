package main

import (
	"bytes"
	"context"
	"os"
	"os/exec"
	"path/filepath"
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
	for _, args := range [][]string{{"--help"}, {"shell", "--help"}, {"cache", "remove", "-h"}} {
		out, diag := checkCLI(t, cli(t, args...), 0)
		if diag != "" {
			t.Fatal(diag)
		}
		for _, term := range []string{"sbx run", "sbx shell", "sbx exec", "--image", "--isolated", "--no-config", "--workspace", "--forward", "--reverse", ".sbx/Containerfile", "localhost", "sbx cache remove", "sbx trust revoke", "--force", "unsaved"} {
			if !strings.Contains(out, term) {
				t.Errorf("help missing %q", term)
			}
		}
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
