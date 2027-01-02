package command_test

import (
	"os"
	"slices"
	"strings"
	"testing"

	"sbx/cmd/cli/command"
	"sbx/proto/host"
)

func TestLaunch(t *testing.T) {
	project := t.TempDir()
	t.Chdir(project)
	cwd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	ids := map[string]bool{}
	for _, test := range []struct {
		prefix []string
		kind   host.Launch_Command
		image  string
		args   []string
	}{
		{[]string{"run"}, host.Launch_RUN, "", nil},
		{[]string{"run", "--image", "claude", "--"}, host.Launch_RUN, "claude", []string{"--version", "--", "", "a b", "-w", "other"}},
		{[]string{"shell", "--image=ubuntu", "--"}, host.Launch_SHELL, "ubuntu", []string{"-c", "pwd"}},
		{[]string{"exec", "--image", "my-tool", "--"}, host.Launch_EXEC, "my-tool", []string{"git", "log", "--", "a b"}},
	} {
		request, err := command.Parse(append(test.prefix, test.args...))
		if err != nil {
			t.Fatal(err)
		}
		l := request.Launch
		if l.GetCommand() != test.kind || l.Workspace != cwd || l.Image != test.image || l.Isolated || l.NoConfig || !slices.Equal(l.Args, test.args) || l.OperationId == "" || ids[l.OperationId] {
			t.Fatalf("%v: %v", test.prefix, l)
		}
		ids[l.OperationId] = true
	}
}

func TestLaunchOptions(t *testing.T) {
	project := t.TempDir()
	for _, flag := range []string{"-i", "--isolated"} {
		request, err := command.Parse([]string{"run", flag, "--no-config", "-w", project, "-f", "1024", "--forward=65535", "-r", "8080", "--reverse", "3000"})
		if err != nil {
			t.Fatal(err)
		}
		l := request.Launch
		if !l.GetIsolated() || !l.NoConfig || l.Workspace != project || !slices.Equal(l.Forward, []uint32{1024, 65535}) || !slices.Equal(l.Reverse, []uint32{8080, 3000}) {
			t.Fatalf("got %v", l)
		}
	}
}

func TestWorkspaceOption(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	request, err := command.Parse([]string{"run", "--workspace", "~/my project"})
	if err != nil || request.Launch.GetWorkspace() != home+"/my project" {
		t.Fatalf("home-relative workspace: %v, %v", request.Launch, err)
	}
}

func TestInvalidLaunch(t *testing.T) {
	for _, args := range [][]string{
		{"claude"}, {"shell", "ubuntu"}, {"run", "private"}, {"run", "-p", "private"}, {"run", "--prompt=private"}, {"run", "--image", "../private"}, {"run", "--image", "UPPER"}, {"run", "--image", ""}, {"run", "--image", strings.Repeat("x", 64)},
		{"run", "--forw", "5000"}, {"run", "--no-config=no"}, {"run", "-w", "--", "private"}, {"run", "--image", "--no-config"}, {"run", "--image", "ubuntu", "--image", "pi"}, {"run", "--workspace="},
		{"exec"}, {"exec", "--"}, {"exec", "git"}, {"exec", "--", ""}, {"exec", "--", "private\x00key"}, {"run", "--", "\xff"},
	} {
		reject(t, args)
	}
	for _, value := range []string{"0", "1023", "65536", "-1", "+3000", "3_000", "３０００", "*:3000", "127.0.0.1:3000", "3000;id"} {
		for _, flag := range []string{"-f", "--reverse"} {
			reject(t, []string{"exec", flag, value, "--", "private"})
		}
	}
}

func reject(t *testing.T, args []string) {
	t.Helper()
	if _, err := command.Parse(args); err == nil || strings.Contains(err.Error(), "private") {
		t.Errorf("%q should fail without echoing guest arguments, got %v", args, err)
	}
}
