package workspace

import (
	"io"
	"os"
	"strings"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/host"
)

func requireReview(t *testing.T, p *host.Prompt, kind host.Prompt_Kind, details ...string) {
	t.Helper()
	if p.GetKind() != kind || p.Id == "" {
		t.Fatalf("expected a %s prompt", kind)
	}
	for _, detail := range details {
		if !strings.Contains(p.Text, detail) {
			t.Errorf("review missing %q: %q", detail, p.Text)
		}
	}
	if strings.Contains(p.Text, "private-marker") {
		t.Fatal("secret in review")
	}
}

func requireRejected(t *testing.T, err error) {
	t.Helper()
	if err == nil || err == io.EOF || status.Code(err) == codes.DeadlineExceeded || strings.Contains(err.Error(), "private-marker") {
		t.Fatalf("expected prompt, bounded rejection without secrets; got %v", err)
	}
}

func putRequestFile(t *testing.T, path, text string) {
	t.Helper()
	checkRequest(t, os.WriteFile(path, []byte(text), 0600))
}

func buildDecision(t *testing.T, s host.Host_ChangeClient, id string, choice host.Decision_Choice) {
	t.Helper()
	d := &host.Decision{PromptId: id, Choice: choice}
	checkRequest(t, s.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: d}}))
}

func TestLaunchApproval(t *testing.T) {
	for _, test := range []string{"approved", "cancel", "wrong-id", "wrong-choice", "wrong-frame", "restrict", "lost", "changed"} {
		t.Run(test, func(t *testing.T) {
			h := requestFixture(t)
			settings := h.home + "/.sbx/config.yaml"
			putRequestFile(t, settings, "env: [TOKEN, OTHER=private-marker]\nnetwork: {rules: [{deny: 192.0.2.19}]}\nssh: {forward_agent: true}")
			l := h.launch()
			l.Reverse = []uint32{8020}
			s := h.execute(t, l)
			id := nextReview(t, s, host.Prompt_PROJECT_TRUST, h.owner.Path)
			if test == "restrict" {
				launchDecision(t, s, id, host.Decision_RESTRICT)
			} else {
				launchDecision(t, s, id, host.Decision_TRUST)
				grant := nextReview(t, s, host.Prompt_HOST_ACCESS, h.owner.Path, "Git", "TOKEN", "SSH_AUTH_SOCK", "host.sbx:8020", "127.0.0.1:8020", "except 192.0.2.19")
				if id == grant {
					t.Fatal("repeated approval identity")
				}
				switch test {
				case "cancel":
					launchDecision(t, s, grant, host.Decision_CANCEL)
				case "wrong-id":
					launchDecision(t, s, id, host.Decision_APPROVE)
				case "wrong-choice":
					launchDecision(t, s, grant, host.Decision_TRUST)
				case "wrong-frame":
					checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: l}}))
				case "lost":
					checkRequest(t, s.CloseSend())
				default:
					if test == "changed" {
						putRequestFile(t, settings, "env: [OTHER]")
					}
					launchDecision(t, s, grant, host.Decision_APPROVE)
				}
			}
			_, err := s.Recv()
			if test == "approved" {
				r := h.resolved(t, err)
				if !r.plan.WantsAgent() || !r.plan.TrustHostCAs || r.plan.Restricted {
					t.Fatal("missing approved settings")
				}
				return
			}
			requireRejected(t, err)
		})
	}
}

func TestProjectBuild(t *testing.T) {
	h := requestFixture(t)
	path := h.owner.Path
	checkRequest(t, os.Mkdir(path+"/.sbx", 0700))
	putRequestFile(t, path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\n")
	putRequestFile(t, path+"/.sbx/config.yaml", "env: [TOKEN=private-marker]")
	s := h.build(t, &host.Build{Workspace: path})
	first, err := s.Recv()
	checkRequest(t, err)
	requireReview(t, first.GetPrompt(), host.Prompt_PROJECT_TRUST, path, "Containerfile")
	buildDecision(t, s, first.GetPrompt().Id, host.Decision_TRUST)
	second, err := s.Recv()
	checkRequest(t, err)
	requireReview(t, second.GetPrompt(), host.Prompt_HOST_ACCESS, path, "CA", "build downloads", "workspace", "future")
	if first.GetPrompt().Id == second.GetPrompt().Id {
		t.Fatal("repeated prompt identity")
	}
	buildDecision(t, s, second.GetPrompt().Id, host.Decision_APPROVE)
	_, err = s.Recv()
	r := h.resolved(t, err)
	if r.workspace != h.owner || !r.plan.WorkspaceImage || !r.plan.TrustHostCAs {
		t.Fatal("wrong build scope")
	}
}

func TestProjectBuildTrust(t *testing.T) {
	for _, test := range []string{"ok", "wrong-id", "wrong-choice", "cancel", "restrict", "lost", "changed-recipe", "retargeted", "missing"} {
		t.Run(test, func(t *testing.T) {
			h := requestFixture(t)
			alias := h.home + "/link"
			checkRequest(t, os.Symlink(h.owner.Path, alias))
			recipe := h.owner.Path + "/.sbx/Containerfile"
			if test != "missing" {
				checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
				putRequestFile(t, recipe, "FROM sbx/ubuntu:latest\n")
			}
			s := h.build(t, &host.Build{Workspace: alias, NoConfig: true})
			first, err := s.Recv()
			checkRequest(t, err)
			requireReview(t, first.GetPrompt(), host.Prompt_PROJECT_TRUST, h.owner.Path)
			id, choice := first.GetPrompt().Id, host.Decision_TRUST
			switch test {
			case "wrong-id":
				id += "stale"
			case "wrong-choice":
				choice = host.Decision_APPROVE
			case "restrict":
				choice = host.Decision_RESTRICT
			case "cancel":
				choice = host.Decision_CANCEL
			case "changed-recipe":
				putRequestFile(t, recipe, "FROM sbx/claude:latest\n")
			case "retargeted":
				checkRequest(t, os.Remove(alias))
				checkRequest(t, os.Symlink(h.home, alias))
			}
			if test == "lost" {
				checkRequest(t, s.CloseSend())
			} else {
				buildDecision(t, s, id, choice)
			}
			_, err = s.Recv()
			if test == "ok" {
				r := h.resolved(t, err)
				if r.workspace != h.owner || !r.plan.WorkspaceImage || r.plan.TrustHostCAs {
					t.Fatal("wrong --no-config build scope")
				}
				return
			}
			requireRejected(t, err)
			if test == "missing" {
				if _, err := os.Lstat(h.owner.Path + "/.sbx"); !os.IsNotExist(err) {
					t.Fatal("build created a project directory")
				}
				checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
				putRequestFile(t, recipe, "FROM sbx/ubuntu:latest\n")
			}
			next := h.build(t, &host.Build{Workspace: h.owner.Path, NoConfig: true})
			event, err := next.Recv()
			checkRequest(t, err)
			requireReview(t, event.GetPrompt(), host.Prompt_PROJECT_TRUST, h.owner.Path)
			buildDecision(t, next, event.GetPrompt().Id, host.Decision_CANCEL)
			_, err = next.Recv()
			requireRejected(t, err)
		})
	}
}
