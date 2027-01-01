package workspace

import (
	"maps"
	"os"
	"slices"
	"strings"
	"testing"

	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/config"
	"sbx/proto"
	"sbx/proto/host"
)

func processFixture(t *testing.T) *requestHost {
	t.Helper()
	h := requestFixture(t)
	h.selected = &oci.ImageConfig{User: "sandbox", Cmd: []string{"/usr/bin/tool", "--plain"}, Env: []string{"HOME=/home/sandbox", "PATH=/usr/bin:/bin", "MODE=img=value", "SSH_AUTH_SOCK=/private-marker"}}
	return h
}

func TestProcessCommand(t *testing.T) {
	for _, tc := range []struct {
		command host.Launch_Command
		want    []string
	}{
		{host.Launch_RUN, []string{"/usr/bin/tool", "--plain", "git", "a b", "", "$HOME"}},
		{host.Launch_SHELL, []string{"/bin/bash", "git", "a b", "", "$HOME"}},
		{host.Launch_EXEC, []string{"git", "a b", "", "$HOME"}},
	} {
		t.Run(tc.command.String(), func(t *testing.T) {
			h := processFixture(t)
			l := h.launch()
			l.Command, l.Args, l.NoConfig = tc.command, []string{"git", "a b", "", "$HOME"}, true
			s := h.execute(t, l)
			launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
			_, err := s.Recv()
			r := h.resolved(t, err)
			p := r.process
			if p == nil || !slices.Equal(p.Args, tc.want) || p.Operation != nil || p.ContainerId != "" || p.ProcessId != "" || p.Terminal != nil {
				t.Fatal("wrong command, pipes or operation scope")
			}
			if !maps.Equal(p.Environment, map[string]string{"HOME": "/home/sandbox", "PATH": "/usr/bin:/bin", "MODE": "img=value"}) || len(p.GitConfig) != 0 {
				t.Fatal("unexpected process environment")
			}
			if r.access == nil || len(r.access.Mounts) > 0 || r.access.Agent != nil {
				t.Fatal("unexpected automatic access")
			}
		})
	}
}

func expectNames(t *testing.T, s host.Host_ExecuteClient, names ...string) {
	t.Helper()
	event, err := s.Recv()
	checkRequest(t, err)
	got := event.GetEnvironment().GetNames()
	slices.Sort(got)
	slices.Sort(names)
	if !slices.Equal(got, names) {
		t.Fatalf("requested %q, want %q", got, names)
	}
}

func sendValues(t *testing.T, s host.Host_ExecuteClient, values map[string]string) {
	t.Helper()
	checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Environment{Environment: &host.EnvironmentValues{Values: values}}}))
}

func approveSettings(t *testing.T, s host.Host_ExecuteClient) {
	t.Helper()
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
	launchDecision(t, s, nextReview(t, s, host.Prompt_HOST_ACCESS), host.Decision_APPROVE)
}

func TestInvocationEnvironment(t *testing.T) {
	h := processFixture(t)
	t.Setenv("TOKEN", "stale")
	putRequestFile(t, h.home+"/.sbx/config.yaml", "env: [TOKEN, MODE, EMPTY]")
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	putRequestFile(t, h.owner.Path+"/.sbx/config.yaml", "env: [MODE=private-marker]")
	xdg := h.home + "/xdg"
	checkRequest(t, os.MkdirAll(xdg+"/git", 0700))
	putRequestFile(t, xdg+"/git/config", "[user]\nname = Example\n[alias]\nmarker = private-marker\n")
	l := h.launch()
	l.Terminal = &rpc.Window{Rows: 42, Columns: 107}
	for _, token := range []string{"first", "second"} {
		s := h.execute(t, l)
		if token == "first" {
			approveSettings(t, s)
		}
		expectNames(t, s, "TOKEN", "EMPTY", "XDG_CONFIG_HOME", "TERM", "NO_COLOR")
		values := map[string]string{"TOKEN": token, "EMPTY": "", "XDG_CONFIG_HOME": xdg, "TERM": "xterm"}
		want := map[string]string{"HOME": "/home/sandbox", "PATH": "/usr/bin:/bin", "TOKEN": token, "MODE": "private-marker", "EMPTY": ""}
		if token == "first" {
			want["TERM"] = "xterm-256color"
		} else {
			values["NO_COLOR"] = ""
		}
		sendValues(t, s, values)
		_, err := s.Recv()
		p := h.resolved(t, err).process
		if !maps.Equal(p.Environment, want) || p.Terminal.GetRows() != 42 || p.Terminal.GetColumns() != 107 {
			t.Fatal("wrong invocation or terminal settings")
		}
		if !strings.Contains(string(p.GitConfig), "Example") || strings.Contains(string(p.GitConfig), "private-marker") {
			t.Fatal("did not isolate Git identity from other XDG settings")
		}
	}
}

func TestStaleSelectionCannotRequestValues(t *testing.T) {
	for _, test := range []string{"trust", "project"} {
		t.Run(test, func(t *testing.T) {
			h := processFixture(t)
			putRequestFile(t, h.home+"/.sbx/config.yaml", "env: [TOKEN]")
			l := h.launch()
			l.Workspace = h.home + "/alias"
			checkRequest(t, os.Symlink(h.owner.Path, l.Workspace))
			h.onSelected = func() {
				if test == "trust" {
					project := config.Project{Home: h.home, Path: h.owner.Path, WorkspaceID: h.owner.ID, Identity: config.Identity(h.owner.Directory)}
					if err := project.Revoke(); err != nil {
						t.Error(err)
					}
				} else if err := os.Remove(l.Workspace); err != nil {
					t.Error(err)
				}
			}
			s := h.execute(t, l)
			approveSettings(t, s)
			_, err := s.Recv()
			requireRejected(t, err)
		})
	}
}

func TestEnvironmentBoundaries(t *testing.T) {
	for _, test := range []string{"image-git", "missing", "extra", "nul", "lost", "wrong-frame", "revoke", "changed", "retargeted"} {
		t.Run(test, func(t *testing.T) {
			h := processFixture(t)
			h.selected.Env = append(h.selected.Env, "GIT_CONFIG_SYSTEM=/image/git")
			settings := h.home + "/.sbx/config.yaml"
			putRequestFile(t, settings, "env: [TOKEN]")
			l := h.launch()
			l.Workspace = h.home + "/alias"
			checkRequest(t, os.Symlink(h.owner.Path, l.Workspace))
			s := h.execute(t, l)
			approveSettings(t, s)
			expectNames(t, s, "TOKEN")
			values := map[string]string{"TOKEN": "private-marker"}
			switch test {
			case "missing":
				delete(values, "TOKEN")
			case "extra":
				values["SSH_AUTH_SOCK"] = "private-marker"
			case "nul":
				values["TOKEN"] += "\x00"
			case "changed":
				putRequestFile(t, settings, "env: [TOKEN, NEW]")
			case "retargeted":
				checkRequest(t, os.Remove(l.Workspace))
				checkRequest(t, os.Symlink(h.home, l.Workspace))
			case "revoke":
				project := config.Project{Home: h.home, Path: h.owner.Path, WorkspaceID: h.owner.ID, Identity: config.Identity(h.owner.Directory)}
				checkRequest(t, project.Revoke())
			}
			switch test {
			case "lost":
				checkRequest(t, s.CloseSend())
			case "wrong-frame":
				launchDecision(t, s, "unexpected", host.Decision_APPROVE)
			default:
				sendValues(t, s, values)
			}
			_, err := s.Recv()
			if test == "image-git" {
				p := h.resolved(t, err).process
				if len(p.GitConfig) != 0 || p.Environment["GIT_CONFIG_SYSTEM"] != "/image/git" || p.Environment["TOKEN"] != "private-marker" {
					t.Fatal("wrong image Git precedence or missing import")
				}
				return
			}
			requireRejected(t, err)
		})
	}
}

func TestMissingImageCommand(t *testing.T) {
	h := processFixture(t)
	h.selected.Cmd = nil
	l := h.launch()
	l.Command, l.Args = host.Launch_EXEC, []string{"git"}
	s := h.execute(t, l)
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_RESTRICT)
	_, err := s.Recv()
	requireRejected(t, err)
}
