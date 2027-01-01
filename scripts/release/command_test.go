package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

const (
	repository = "Example-Org/Sandbox"
	canary     = "fixture-release-secret"
	archive    = "source archive\x00"
)

// Only these links are on the release command's PATH. Real Git is restricted
// to the disposable checkout, with all transport protocols disabled.
func TestMain(m *testing.M) {
	switch tool := filepath.Base(os.Args[0]); tool {
	case "release":
		main()
	case "git", "gh", "curl", "brew":
		os.Exit(runTool(tool, os.Args[1:]))
	default:
		os.Exit(m.Run())
	}
}

type call struct {
	Tool  string
	Args  []string
	Token bool
	Leak  bool
}

func (c call) operation() string {
	args := c.Args
	for c.Tool == "git" && len(args) >= 2 && args[0] == "-c" {
		args = args[2:]
	}
	if len(args) == 0 {
		return ""
	}
	return args[0]
}

func runTool(tool string, args []string) int {
	token, present := os.LookupEnv("GH_TOKEN")
	c := call{Tool: tool, Args: args, Token: present, Leak: present && token != canary}
	for _, value := range os.Environ() {
		if value != "GH_TOKEN="+canary && strings.Contains(value, canary) {
			c.Leak = true
		}
	}
	for _, arg := range args {
		if strings.Contains(arg, canary) {
			c.Leak = true
		}
	}
	log, err := os.OpenFile("calls", os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil || json.NewEncoder(log).Encode(c) != nil || log.Close() != nil {
		return 97
	}
	operation := c.operation()
	if operation == "" || c.Leak {
		return 98
	}
	if os.Getenv("FAIL") == operation {
		return 19
	}
	if tool == "gh" && (operation == "api" || operation == "release") {
		data, err := os.ReadFile("after-" + operation)
		if err != nil || os.WriteFile("refs", data, 0600) != nil {
			return 98
		}
		return 0
	}
	if tool == "curl" || tool == "git" && operation == "ls-remote" {
		path := "archive"
		if tool == "git" {
			path = "refs"
		}
		data, err := os.ReadFile(path)
		if err != nil {
			return 1
		}
		os.Stdout.Write(data)
		return 0
	}
	if tool == "git" {
		switch operation {
		case "fetch", "push":
			return 0
		case "rev-parse", "diff", "ls-files", "ls-tree", "show", "commit":
			if present {
				return 98
			}
			cmd := exec.Command(os.Getenv("REAL_GIT"), args...)
			cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
			if cmd.Run() != nil {
				return 1
			}
			return 0
		}
	}
	return 98
}

type checkout struct {
	t                                          *testing.T
	dir, gitPath, commit, formula, url, digest string
	env                                        map[string]string
	calls                                      []call
}

func newCheckout(t *testing.T) *checkout {
	t.Helper()
	gitPath, err := exec.LookPath("git")
	if err != nil {
		t.Fatal(err)
	}
	f := &checkout{t: t, dir: t.TempDir(), gitPath: gitPath, formula: emptyFormula(t), digest: fmt.Sprintf("%x", sha256.Sum256([]byte(archive)))}
	for _, name := range []string{"cmd/cli", "Formula", "bin", "runner temp"} {
		if err := os.MkdirAll(filepath.Join(f.dir, name), 0700); err != nil {
			t.Fatal(err)
		}
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"release", "git", "gh", "curl", "brew"} {
		if err := os.Symlink(self, filepath.Join(f.dir, "bin", name)); err != nil {
			t.Fatal(err)
		}
	}
	f.write("Formula/sbx.rb", f.formula)
	f.write("cmd/cli/VERSION", "1.2.9\n")
	f.write("archive", archive)
	f.git("init", "-q")
	f.env = map[string]string{"GITHUB_REPOSITORY": repository, "GH_TOKEN": canary, "GITHUB_TOKEN": canary}
	f.commitSource()
	return f
}

func (f *checkout) commitSource() {
	f.git("add", "Formula/sbx.rb", "cmd/cli/VERSION")
	f.commitIndex()
}

func (f *checkout) commitIndex() {
	f.git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "Source")
	f.commit = strings.TrimSpace(f.git("rev-parse", "HEAD"))
	f.url = "https://github.com/" + repository + "/archive/" + f.commit + ".tar.gz"
	f.env["GITHUB_SHA"] = f.commit
	f.write("refs", f.commit+"\trefs/heads/main\n")
}

func (f *checkout) write(name, text string) {
	f.t.Helper()
	if err := os.WriteFile(filepath.Join(f.dir, name), []byte(text), 0600); err != nil {
		f.t.Fatal(err)
	}
}

func (f *checkout) read(name string) string {
	f.t.Helper()
	data, err := os.ReadFile(filepath.Join(f.dir, name))
	if err != nil {
		f.t.Fatal(err)
	}
	return string(data)
}

func (f *checkout) command(path string, args ...string) *exec.Cmd {
	ctx, cancel := context.WithTimeout(f.t.Context(), 15*time.Second)
	f.t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Dir = f.dir
	cmd.Env = []string{"PATH=" + filepath.Join(f.dir, "bin"), "HOME=" + f.dir, "REAL_GIT=" + f.gitPath,
		"GIT_CONFIG_NOSYSTEM=1", "GIT_ALLOW_PROTOCOL=", "GORACE=atexit_sleep_ms=0", "RUNNER_TEMP=" + filepath.Join(f.dir, "runner temp")}
	return cmd
}

func (f *checkout) git(args ...string) string {
	f.t.Helper()
	out, err := f.command(f.gitPath, args...).CombinedOutput()
	if err != nil {
		f.t.Fatalf("git %v: %v: %s", args, err, out)
	}
	return string(out)
}

func (f *checkout) checkDownload(args []string) {
	f.t.Helper()
	if len(args) == 0 || args[0] != "--disable" && args[0] != "-q" {
		f.t.Fatal("curl must ignore the user configuration before any other options")
	}
	var fail, follow bool
	var urls []string
	var protocols, redirects string
	for i := 1; i < len(args); i++ {
		switch args[i] {
		case "-f", "--fail", "--fail-with-body":
			fail = true
		case "-L", "--location":
			follow = true
		case "--silent", "--show-error", "-s", "-S":
		case "--proto", "--proto-redir", "--url":
			if i+1 >= len(args) {
				f.t.Fatalf("incomplete curl request: %q", args)
			}
			switch args[i] {
			case "--proto":
				protocols = args[i+1]
			case "--proto-redir":
				redirects = args[i+1]
			case "--url":
				urls = append(urls, args[i+1])
			}
			i++
		default:
			urls = append(urls, args[i])
		}
	}
	if !fail || !follow || protocols != "=https" || redirects != "=https" || !slices.Equal(urls, []string{f.url}) {
		f.t.Fatalf("unexpected archive request: %q", args)
	}
}

func (f *checkout) run(action string, wantSuccess bool) string {
	f.t.Helper()
	f.write("calls", "")
	cmd := f.command(filepath.Join(f.dir, "bin/release"), action)
	for key, value := range f.env {
		cmd.Env = append(cmd.Env, key+"="+value)
	}
	var out, diag bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &diag
	err := cmd.Run()
	if (err == nil) != wantSuccess || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() < 0 || strings.Contains(out.String()+diag.String(), canary) {
		f.t.Fatalf("%s: %v, stdout=%q stderr=%q", action, err, out.String(), diag.String())
	}
	f.calls = nil
	for line := range strings.Lines(f.read("calls")) {
		var c call
		if err := json.Unmarshal([]byte(line), &c); err != nil {
			f.t.Fatal(err)
		}
		op := c.operation()
		needsToken := action == "publish" && (c.Tool == "gh" || c.Tool == "git" && op == "push")
		if c.Leak || c.Token != needsToken {
			f.t.Fatalf("incorrect credential handling for %s %s", c.Tool, op)
		}
		switch c.Tool {
		case "curl":
			f.checkDownload(c.Args)
		case "gh":
			f.checkGitHub(c)
		case "git":
			switch op {
			case "rev-parse", "diff", "ls-files", "commit":
			case "push":
				if len(c.Args) < 3 || !slices.Equal(c.Args[len(c.Args)-3:], []string{"push", "origin", "HEAD:refs/heads/main"}) {
					f.t.Fatalf("unexpected push: %v", c.Args)
				}
			case "fetch", "ls-tree", "show":
				if action != "check" || f.env["GITHUB_EVENT_NAME"] != "push" {
					f.t.Fatalf("unexpected history lookup: %v", c.Args)
				}
			case "ls-remote":
				if action == "verify" || !slices.Contains(c.Args, "--refs") || !slices.Contains(c.Args, "origin") || !slices.Contains(c.Args, "refs/heads/main") || !slices.Contains(c.Args, "refs/tags/v1.2.9") {
					f.t.Fatalf("unexpected remote query: %v", c.Args)
				}
			default:
				f.t.Fatalf("unexpected git call: %v", c.Args)
			}
		default:
			f.t.Fatalf("unexpected tool: %s", c.Tool)
		}
		f.calls = append(f.calls, c)
	}
	if action != "publish" {
		f.noWrites()
	}
	if !wantSuccess {
		if out.Len() != 0 || diag.Len() == 0 {
			f.t.Fatalf("expected diagnostic only, got %q, %q", out.String(), diag.String())
		}
		return diag.String()
	}
	return out.String()
}

func (f *checkout) expectedFormula() string {
	fields := fmt.Sprintf("  url %q\n  version \"1.2.9\"\n  sha256 %q\n", f.url, f.digest)
	return strings.Replace(emptyFormula(f.t), endStable, fields+endStable, 1)
}

func (f *checkout) downloaded() bool {
	return slices.ContainsFunc(f.calls, func(c call) bool { return c.Tool == "curl" })
}

func TestReleaseVerify(t *testing.T) {
	f := newCheckout(t)
	for range 2 {
		if f.run("verify", true) != f.expectedFormula() || !f.downloaded() {
			t.Fatal("verify did not print the proposed formula for the downloaded source")
		}
	}
	f.write("archive", "")
	f.run("verify", false)
	if err := os.Remove(filepath.Join(f.dir, "archive")); err != nil {
		t.Fatal(err)
	}
	f.run("verify", false)
}

func TestReleaseVerifyReplacesPreviousStable(t *testing.T) {
	f := newCheckout(t)
	previous := strings.NewReplacer(f.commit, strings.Repeat("b", 40), "1.2.9", "1.2.8", f.digest, strings.Repeat("a", 64))
	f.formula = previous.Replace(f.expectedFormula())
	f.write("Formula/sbx.rb", f.formula)
	f.commitSource()
	if f.run("verify", true) != f.expectedFormula() {
		t.Fatal("verify did not replace only the previous stable source")
	}
}

func TestReleaseDoesNotFollowLinkedInputs(t *testing.T) {
	for _, path := range []string{"cmd/cli/VERSION", "Formula/sbx.rb"} {
		t.Run(path, func(t *testing.T) {
			f := newPublication(t)
			file := filepath.Join(f.dir, path)
			if err := os.Rename(file, file+".untracked"); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(filepath.Base(file)+".untracked", file); err != nil {
				t.Fatal(err)
			}
			f.commitSource()
			f.run("publish", false)
			f.noWrites()
			if f.downloaded() {
				t.Fatal("downloaded an archive using an untracked link target")
			}
		})
	}
}

func TestReleaseRequiresCommittedInputs(t *testing.T) {
	for _, path := range []string{"cmd/cli/VERSION", "Formula/sbx.rb"} {
		t.Run(path, func(t *testing.T) {
			f := newPublication(t)
			f.git("rm", "--cached", path)
			f.commitIndex()
			if diag := f.run("publish", false); f.downloaded() || !strings.Contains(diag, "input") {
				t.Fatalf("expected an untracked input refusal, got %q", diag)
			}
			f.noWrites()
		})
	}
}

func TestReleaseRejectsInvalidCoordinatesBeforeDownload(t *testing.T) {
	for key, values := range map[string][]string{
		"GITHUB_REPOSITORY": {"", "owner/../other", "a/#{code}", "a/.."},
		"GITHUB_SHA":        {"main", "", strings.Repeat("0", 40), strings.Repeat("a", 40)},
	} {
		f := newCheckout(t)
		for _, value := range values {
			f.env[key] = value
			f.run("verify", false)
			if f.downloaded() {
				t.Errorf("requested an archive with %s=%q", key, value)
			}
		}
	}
	f := newCheckout(t)
	f.write("cmd/cli/VERSION", "1.2.10\n")
	f.run("verify", false)
	if f.downloaded() {
		t.Error("requested an archive for an uncommitted version")
	}
}
