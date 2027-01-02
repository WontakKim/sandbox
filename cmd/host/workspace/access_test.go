package workspace

import (
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"sbx/proto/host"
)

func TestAgentAccessReview(t *testing.T) {
	for _, test := range []string{"approved", "wrong-id", "cancel", "missing"} {
		t.Run(test, func(t *testing.T) {
			h := processFixture(t)
			putRequestFile(t, h.home+"/.sbx/config.yaml", `ssh: {forward_agent: true}
git: {user: {name: private-marker, email: test@example.invalid}}`)
			dir, err := os.MkdirTemp("", "u")
			checkRequest(t, err)
			t.Cleanup(func() { os.RemoveAll(dir) })
			root, err := filepath.EvalSymlinks(dir)
			checkRequest(t, err)
			path := root + "/s"
			listener, err := net.Listen("unix", path)
			checkRequest(t, err)
			t.Cleanup(func() { listener.Close() })
			s := h.execute(t, h.launch())
			launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
			lookup := nextReviewWithNotice(t, s, host.Prompt_HOST_ACCESS, []string{"SSH_AUTH_SOCK"},
				`look up SSH AUTH SOCK on (your )?Mac`, `SSH agent forwarding`)
			launchDecision(t, s, lookup, host.Decision_APPROVE)
			expectNames(t, s, "SSH_AUTH_SOCK")
			if test == "missing" {
				sendValues(t, s, nil)
			} else {
				sendValues(t, s, map[string]string{"SSH_AUTH_SOCK": path})
				event, err := s.Recv()
				checkRequest(t, err)
				p := event.GetPrompt()
				requireReview(t, p, host.Prompt_HOST_ACCESS, h.owner.Path, path)
				requireNotices(t, p, `Mac SSH agent`, `workspace commands (can|may) list public identities`,
					`comments`, `request signatures`, `now and for future requests`)
				requireCompactRows(t, strings.NewReplacer(h.owner.Path, "/example", path, "/tmp/agent.sock").Replace(p.Text))
				id := p.Id
				choice := host.Decision_APPROVE
				if test == "wrong-id" {
					id = lookup
				}
				if test == "cancel" {
					choice = host.Decision_CANCEL
				}
				launchDecision(t, s, id, choice)
			}
			_, err = s.Recv()
			if test != "approved" {
				requireRejected(t, err)
				return
			}
			r := h.resolved(t, err)
			if r.access.Agent == nil || r.access.Agent.Path != path || len(r.access.Mounts) != 0 {
				t.Fatal("invalid agent authority")
			}
			if _, ok := r.process.Environment["SSH_AUTH_SOCK"]; ok {
				t.Fatal("passed host agent to guest process")
			}
			if !strings.Contains(string(r.process.GitConfig), "private-marker") {
				t.Fatal("missing configured Git identity")
			}
		})
	}
}

func TestNewHistoryReview(t *testing.T) {
	h := processFixture(t)
	h.selected.Cmd = []string{"claude"}
	h.selected.Env = append(h.selected.Env, "GIT_CONFIG_SYSTEM=/image/git")
	putRequestFile(t, h.home+"/.sbx/config.yaml", "claude: {sessions: true}")
	s := h.execute(t, h.launch())
	approveSettings(t, s)
	id := nextReview(t, s, host.Prompt_HOST_ACCESS, "Create", "history", "persist", h.home+"/.claude/projects/", "/home/sandbox/.claude/projects/-workspace")
	launchDecision(t, s, id, host.Decision_CANCEL)
	_, err := s.Recv()
	requireRejected(t, err)
	if _, err := os.Lstat(h.home + "/.claude/projects"); !os.IsNotExist(err) {
		t.Fatal("created history without approval")
	}
}

func TestFileAccessReview(t *testing.T) {
	for _, test := range []string{"approved", "changed", "cancel"} {
		t.Run(test, func(t *testing.T) {
			h := processFixture(t)
			h.selected.Cmd = []string{"/usr/bin/codex"}
			h.selected.Env = append(h.selected.Env, "GIT_CONFIG_SYSTEM=/image/git")
			checkRequest(t, os.Mkdir(h.home+"/.codex", 0700))
			instruction := h.home + "/.codex/AGENTS.md"
			putRequestFile(t, instruction, "private-marker")
			putRequestFile(t, h.home+"/guide", "private-marker")
			checkRequest(t, os.Symlink("guide", h.home+"/alias"))
			checkRequest(t, os.Mkdir(h.home+"/data", 0700))
			putRequestFile(t, h.home+"/.sbx/config.yaml", `share:
  - {source: ~/alias, target: /references}
  - {source: ~/data, target: /datasets, writable: true}
`)
			l := h.launch()
			l.Command, l.Args = host.Launch_EXEC, []string{"git", "status"}
			s := h.execute(t, l)
			approveSettings(t, s)
			event, err := s.Recv()
			checkRequest(t, err)
			p := event.GetPrompt()
			requireReview(t, p, host.Prompt_HOST_ACCESS, h.owner.Path, instruction, "/home/sandbox/.codex/AGENTS.md", h.home+"/guide", h.home+"/alias", h.home+"/data")
			text := strings.NewReplacer(h.owner.Path, "/example", h.home, "/user").Replace(p.Text)
			requireCompactRows(t, text)
			for _, row := range []string{
				`Mac.*read-only file.*/user/guide.*via.*/user/alias.*→.*/references`,
				`Mac.*read-write directory.*/user/data.*→.*/datasets`,
			} {
				if !regexp.MustCompile(row).MatchString(text) {
					t.Errorf("file review missing route %q: %q", row, text)
				}
			}
			requireNotices(t, p, `changes persist on (your )?Mac`)
			id := p.Id
			if test == "changed" {
				checkRequest(t, os.Rename(h.home+"/guide", h.home+"/old"))
				putRequestFile(t, h.home+"/guide", "new")
			}
			choice := host.Decision_APPROVE
			if test == "cancel" {
				choice = host.Decision_CANCEL
			}
			launchDecision(t, s, id, choice)
			_, err = s.Recv()
			if test != "approved" {
				requireRejected(t, err)
				return
			}
			r := h.resolved(t, err)
			want := map[string]string{"/home/sandbox/.codex/AGENTS.md": instruction, "/references": h.home + "/guide", "/datasets": h.home + "/data"}
			for _, m := range r.access.Mounts {
				if m.Source.Path != want[m.Target] || m.Writable != (m.Target == "/datasets") {
					t.Fatalf("unexpected grant for %s", m.Target)
				}
				delete(want, m.Target)
			}
			if len(want) > 0 || r.access.Agent != nil {
				t.Fatal("wrong file scope")
			}
			checkRequest(t, r.access.Recheck())
			checkRequest(t, os.Remove(h.home+"/alias"))
			if r.access.Recheck() == nil {
				t.Fatal("accepted stale approval after source changed")
			}
		})
	}
}
