package main

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/google/shlex"

	"sbx/cmd/cli/command"
	"sbx/cmd/cli/terminal"
	"sbx/proto"
	"sbx/proto/host"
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

func TestVersion(t *testing.T) {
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
}

func localCLI(t *testing.T, code int, args ...string) (string, string) {
	t.Helper()
	cmd := cli(t, args...)
	cmd.Env = append(cmd.Env, "TERM=xterm")
	sibling(t, cmd, "")
	out, diag := checkCLI(t, cmd, code)
	if _, err := os.Stat(filepath.Join(cmd.Dir, "args")); !os.IsNotExist(err) {
		t.Fatalf("%v reached sbx-host: %v", args, err)
	}
	if strings.Contains(out+diag, "\x1b") {
		t.Fatalf("%v: terminal escapes on pipes", args)
	}
	return out, diag
}

func helpOutput(t *testing.T, args ...string) string {
	t.Helper()
	out, diag := localCLI(t, 0, args...)
	if diag != "" {
		t.Fatalf("%v: unexpected stderr: %q", args, diag)
	}
	return out
}

func TestHelpIndex(t *testing.T) {
	out := helpOutput(t, "--help")
	if helpOutput(t, "-h") != out || helpOutput(t) != out {
		t.Error("sbx, sbx -h and sbx --help disagree")
	}
	lines := strings.Split(strings.TrimSuffix(out, "\n"), "\n")
	if len(lines) > 24 {
		t.Errorf("help needs %d lines on an 80x24 terminal", len(lines))
	}
	for _, line := range lines {
		if terminal.Width(line) > 80 {
			t.Errorf("line wraps on an 80x24 terminal: %q", line)
		}
	}
	for _, term := range []string{"sbx run", "--image", "--isolated", "--workspace", "-h", "-v", "--version", "sbx COMMAND --help"} {
		if !regexp.MustCompile(`(^|[\s,(])` + term + `\b`).MatchString(out) {
			t.Errorf("index missing %q", term)
		}
	}
	group := ""
	commands := map[string]string{
		"run": "Run", "shell": "Run", "exec": "Run",
		"ls": "Workspaces", "ps": "Workspaces", "stop": "Workspaces", "trust revoke": "Workspaces",
		"images": "Images", "build": "Images",
		"cache ls": "Cache", "cache remove": "Cache", "cache prune": "Cache",
	}
	for _, line := range lines {
		line = strings.TrimSuffix(strings.TrimSpace(line), ":")
		switch line {
		case "Run", "Workspaces", "Images", "Cache":
			group = line
		}
		for name, want := range commands {
			if group == want && strings.HasPrefix(strings.TrimPrefix(line, "sbx "), name+" ") {
				if strings.Contains(line, ". ") {
					t.Errorf("keep only one action phrase in the index: %q", line)
				}
				delete(commands, name)
			}
		}
	}
	if len(commands) > 0 {
		t.Errorf("missing commands in groups: %v", commands)
	}
}

func helpExamples(body, name string) []string {
	// A command can stand alone or follow a label or shell prompt.
	line := regexp.MustCompile(`(?m)^[ \t]*(?:[^:\n]+:[ \t]*)?(?:\$ )?(sbx ` + regexp.QuoteMeta(name) + `(?:[ \t]+.*)?)$`)
	var examples []string
	for _, match := range line.FindAllStringSubmatch(body, -1) {
		examples = append(examples, match[1])
	}
	return examples
}

func TestHelpSelection(t *testing.T) {
	for _, tc := range []struct {
		command string
		terms   []string
	}{
		{"run", []string{"--image", "--isolated", "--no-config", "--workspace", "--forward", "--reverse", ".sbx/Containerfile", "localhost"}},
		{"shell", []string{"Bash", "--isolated", "--image"}},
		{"exec", []string{"-- COMMAND", "--isolated", "--image"}},
		{"ls", []string{"--running", "--quiet", "--format", "json", "12"}},
		{"ps", []string{"--image", "--quiet", "--format", "json", "12"}},
		{"stop", []string{"--workspace", "--all", "--force", "12", "confirm", "descendants", "unsaved"}},
		{"images", []string{"--format", "json", "logical"}},
		{"build", []string{"--workspace", "--no-config", ".sbx/Containerfile"}},
		{"trust revoke", []string{"saved permissions", "retain access"}},
		{"trust", []string{"sbx trust revoke", "--help"}},
		{"cache ls", []string{"allocated", "exclusive", "shared blocks", "unknown"}},
		{"cache remove", []string{"sbx cache remove .", "current project"}},
		{"cache prune", []string{"obsolete", "unfinished", "--all", "valid", "images remain"}},
		{"cache", []string{"ls", "remove", "prune", "--help"}},
	} {
		t.Run(tc.command, func(t *testing.T) {
			args := strings.Fields(tc.command)
			out := helpOutput(t, append(args, "--help")...)
			if short := helpOutput(t, append(args, "-h")...); short != out {
				t.Error("-h and --help disagree")
			}
			usage, body, _ := strings.Cut(out, "\n")
			if !strings.Contains(usage, "sbx "+tc.command) || len(helpExamples(body, tc.command)) == 0 {
				t.Errorf("expected usage and an example for sbx %s", tc.command)
			}
			if tc.command == "shell" && !regexp.MustCompile(`(?m)sbx shell[ \t]*$`).MatchString(body) {
				t.Error("show how to start Bash with just sbx shell")
			}
			if !strings.HasPrefix(tc.command, "cache") && strings.Contains(out, "sbx cache prune") ||
				tc.command != "stop" && strings.Contains(out, "--force") ||
				!slices.Contains([]string{"run", "shell", "exec"}, tc.command) && strings.Contains(out, "--isolated") {
				t.Error("unexpected options for other commands")
			}
			text := strings.Join(strings.Fields(out), " ")
			for _, term := range tc.terms {
				if !strings.Contains(text, term) {
					t.Errorf("help missing %q", term)
				}
			}
		})
	}
}

func TestHelpRunExamples(t *testing.T) {
	out := helpOutput(t, "run", "--help")
	_, body, _ := strings.Cut(out, "\n")
	examples := helpExamples(body, "run")
	if len(examples) < 2 {
		t.Fatal("show multiple run examples")
	}
	var hasIsolated, hasForward, hasGuestArgs bool
	for _, example := range examples {
		args, err := shlex.Split(strings.TrimPrefix(example, "sbx "))
		if err != nil {
			t.Fatalf("invalid quoting in example %q: %v", example, err)
		}
		request, err := command.Parse(args)
		if err != nil || request.Launch == nil {
			t.Fatalf("invalid example %q: %v", example, err)
		}
		launch := request.Launch
		// Parse resolves an omitted workspace to the current directory, just like -w .
		options := args[:len(args)-len(launch.Args)]
		hasWorkspace := slices.ContainsFunc(options, func(arg string) bool {
			flag, _, _ := strings.Cut(arg, "=")
			return flag == "-w" || flag == "--workspace"
		})
		hasIsolated = hasIsolated || launch.Isolated
		hasForward = hasForward || hasWorkspace && len(launch.Forward) > 0
		hasGuestArgs = hasGuestArgs || len(launch.Args) > 0
	}
	if !hasIsolated || !hasForward || !hasGuestArgs {
		t.Errorf("show isolation, forwarding for a project and guest arguments: %q", examples)
	}
}

func TestHelpContext(t *testing.T) {
	for _, tc := range []struct {
		args, command string
	}{
		{"run --image private-value -h -- --help", "run"},
		{"cache remove private-value --help", "cache remove"},
		{"cache private-value -h", "cache"},
		{"private-value --help", ""},
	} {
		out := helpOutput(t, strings.Fields(tc.args)...)
		if strings.Contains(out, "private-value") || out != helpOutput(t, append(strings.Fields(tc.command), "--help")...) {
			t.Errorf("%s should show only the %q help page", tc.args, tc.command)
		}
	}
}

func TestHelpBuild(t *testing.T) {
	out := helpOutput(t, "build", "--help")
	requireBuildWarnings(t, out)
	requireStatement(t, out, `project builds?`, `(requires?|needs?) project trust|project trust is required`, `even (with|under) --no-config`)
}

func TestHelpCacheRemoval(t *testing.T) {
	cache := helpOutput(t, "cache", "remove", "-h")
	line, body, _ := strings.Cut(cache, "\n")
	if !regexp.MustCompile(`(?m)sbx cache remove [a-z0-9][a-z0-9-]*[ \t]*$`).MatchString(body) || !strings.Contains(body, "sbx cache remove .") {
		t.Error("show removal examples for both a named image and the current project")
	}
	// The next line may start with prose such as "sbx removes its prepared cache".
	const imageOperand = `(\.|[a-z0-9][a-z0-9-]*|<[a-z][a-z0-9_-]*>)`
	usage := regexp.MustCompile(`(?i)\bsbx\s+cache\s+remove[ \t]+` + imageOperand + `(\s|$)`).FindStringIndex(line)
	if usage == nil {
		t.Fatal("cache remove help must show a required image argument or .")
	}
	description := strings.ToLower(strings.Join(strings.Fields(cache[usage[1]:]), " "))
	// The verb in an example isn't a description of what gets removed.
	description = strings.ReplaceAll(description, "sbx cache remove", "")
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

func TestHelpTerminal(t *testing.T) {
	for _, args := range [][]string{{"--help"}, {"run", "-h"}} {
		plain := helpOutput(t, args...)
		for _, env := range [][]string{{"TERM=xterm"}, {"TERM=dumb"}, {"TERM=xterm", "NO_COLOR="}} {
			cmd := cli(t, args...)
			cmd.Env = append(cmd.Env, env...)
			master, slave := openPTY(t)
			cmd.Stdout = slave
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			done := make(chan error, 1)
			go func() {
				err := cmd.Wait()
				_, writeErr := slave.WriteString("<end>")
				done <- errors.Join(err, writeErr)
			}()
			out := strings.TrimSuffix(strings.ReplaceAll(readUntil(t, master, "<end>"), "\r\n", "\n"), "<end>")
			if err := <-done; err != nil {
				t.Fatal(err)
			}
			if slices.Equal(env, []string{"TERM=xterm"}) {
				heading, command := "Run", "run"
				if args[0] == "run" {
					heading, command = "Options", "sbx run"
				}
				for _, label := range []string{heading, command} {
					if !regexp.MustCompile(`\x1b\[[0-9;]*[1-9][0-9;]*m` + label).MatchString(out) {
						t.Errorf("expected styling on %q", label)
					}
				}
				out = regexp.MustCompile(`\x1b\[[0-9;]*m`).ReplaceAllString(out, "")
			}
			if out != plain {
				t.Errorf("%v with %v: terminal styling changed help text", args, env)
			}
		}
	}
}

func TestHelpAfterSeparator(t *testing.T) {
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		if !slices.Equal(l.Args, []string{"-h", "--help"}) {
			t.Errorf("guest arguments: %q", l.Args)
		}
		if err := started(s); err != nil {
			return err
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{Code: 7}})
	}}
	out, diag := checkCLI(t, launchCLI(t, r, "run", "--", "-h", "--help"), 7)
	if out != "" || diag != "" {
		t.Fatalf("unexpected help: %q %q", out, diag)
	}
}

func TestUsageError(t *testing.T) {
	for _, tc := range []struct {
		args, command string
	}{
		{"claude", "sbx"},
		{"secret", "sbx"},
		{"run --prompt=secret", "sbx run"},
		{"run -w -- secret --help", "sbx run"},
		{"exec", "sbx exec"},
		{"exec --", "sbx exec"},
		{"stop --all -w .", "sbx stop"},
		{"stop --force=yes", "sbx stop"},
		{"stop --image", "sbx stop"},
		{"cache remove", "sbx cache remove"},
		{"cache", "sbx cache"},
		{"cache secret", "sbx cache"},
		{"trust", "sbx trust"},
		{"trust secret", "sbx trust"},
		{"trust revoke secret", "sbx trust revoke"},
		{"cache ls secret", "sbx cache ls"},
		{"cache prune secret", "sbx cache prune"},
		{"images --format secret", "sbx images"},
		{"ls secret", "sbx ls"},
		{"ps secret", "sbx ps"},
		{"build ../secret", "sbx build"},
		{"shell --reverse secret", "sbx shell"},
	} {
		args := strings.Fields(tc.args)
		out, diag := localCLI(t, 2, args...)
		if !strings.Contains(diag, "Usage: "+tc.command) || !strings.Contains(diag, tc.command+" --help") || strings.Count(diag, "\n") > 4 {
			t.Errorf("expected brief %s usage and help hint: %q", tc.command, diag)
		}
		for _, line := range strings.Split(diag, "\n") {
			if terminal.Width(line) > 80 {
				t.Errorf("usage wraps on an 80-column terminal: %q", line)
			}
		}
		if args[0] == "exec" && strings.Count(diag, "-- COMMAND") != 1 {
			t.Errorf("show required command syntax once: %q", diag)
		}
		if tc.args == "cache remove" && !strings.Contains(diag, "sbx cache remove IMAGE") {
			t.Errorf("missing image operand: %q", diag)
		}
		if !slices.Contains([]string{"run", "shell", "exec", "ps"}, args[0]) && strings.Contains(diag, "--image") {
			t.Errorf("%s should not recommend --image: %q", tc.args, diag)
		}
		if out != "" || !strings.Contains(diag, "Error:") || strings.Contains(diag, "secret") {
			t.Fatalf("out=%q err=%q", out, diag)
		}
	}
}
