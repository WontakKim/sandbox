package workspace

import (
	"context"
	"io"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/creack/pty"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/cli/terminal"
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

func requireCompactRows(t *testing.T, text string) {
	t.Helper()
	for line := range strings.SplitSeq(text, "\n") {
		if terminal.Width(line) > 80 {
			t.Errorf("line wraps at 80 columns: %q", line)
		}
	}
}

func TestFreshTrustPrompt(t *testing.T) {
	const project = "/Users/dev/example"
	if os.Args[len(os.Args)-1] == "fresh-trust" {
		h := requestFixture(t)
		event, err := h.execute(t, h.launch()).Recv()
		checkRequest(t, err)
		prompt := event.GetPrompt()
		requireReview(t, prompt, host.Prompt_PROJECT_TRUST, h.owner.Path)
		// A test runner's temporary path can itself wrap several rows.
		prompt.Text = strings.ReplaceAll(prompt.Text, h.owner.Path, project)
		decision, err := terminal.Decide(t.Context(), prompt, true)
		checkRequest(t, err)
		if decision.Choice != host.Decision_CANCEL {
			t.Fatal("Enter did not cancel")
		}
		return
	}

	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	bin, err := os.Executable()
	checkRequest(t, err)
	cmd := exec.CommandContext(ctx, bin, "-test.run=^TestFreshTrustPrompt$", "--", "fresh-trust")
	cmd.Env = []string{"HOME=" + t.TempDir(), "TMPDIR=" + os.TempDir(), "TERM=dumb"}
	master, slave, err := pty.Open()
	checkRequest(t, err)
	defer master.Close()
	defer slave.Close()
	cmd.Stdin, cmd.Stderr = slave, slave
	checkRequest(t, pty.Setsize(master, &pty.Winsize{Rows: 24, Cols: 80}))
	_, err = master.WriteString("\n")
	checkRequest(t, err)
	var report strings.Builder
	cmd.Stdout = &report
	checkRequest(t, cmd.Start())
	checkRequest(t, slave.Close())
	data, err := io.ReadAll(master)
	if waitErr := cmd.Wait(); waitErr != nil {
		t.Fatalf("rendering prompt: %v\n%s", waitErr, report.String())
	}
	checkRequest(t, err)
	text := strings.TrimPrefix(string(data), "\r\n")
	t.Logf("fresh consent:\n%s", text)
	if rows := 1 + strings.Count(text, "\n"); rows > 13 {
		t.Errorf("fresh prompt uses %d lines; want at most 13", rows)
	}
	requireCompactRows(t, strings.ReplaceAll(text, "\r\n", "\n"))
	before, choices, found := strings.Cut(text, "[T]rust")
	if !found || !strings.Contains(choices, "[R]") || !strings.Contains(choices, "[C]") || !strings.Contains(choices, "Enter") {
		t.Error("missing trust choices or Enter default")
	}
	for _, detail := range []string{project, ".sbx/config.yaml", ".sbx/Containerfile", "COPY", "CA", "Git", "IPv4"} {
		if !strings.Contains(before, detail) {
			t.Errorf("missing %q before decision", detail)
		}
	}
}

func requireTrustScope(t *testing.T, p *host.Prompt, project string, canRestrict bool) {
	t.Helper()
	requireReview(t, p, host.Prompt_PROJECT_TRUST, project, "/workspace", ".sbx/config.yaml", ".sbx/Containerfile", "COPY")
	requireNotices(t, p,
		`Mac project (at )?workspace (is )?read write`,
		`(top level|root) sbx (build context|recipe and COPY inputs) (is )?read only`,
		`(file and Git (changes|edits)|changes to files or Git) (can|may) (affect|influence) (later|future) builds`,
		`review sbx config yaml sbx Containerfile and (its )?COPY inputs before (you )?trust(ing)?`,
		`(T|trust) (covers|includes|persists across) future changes to project settings`,
		`automatic rebuilds (on|after) (build )?input changes without (asking|another approval)`,
		`(other|new) (Mac |host )?access ((needs|requires) )?separate approval`,
		`builds (can|may) (use the network|go online) (despite workspace (network )?rules|even if workspace rules block outbound (connections|traffic))`)
	if regexp.MustCompile(`\bR\b`).MatchString(strings.ReplaceAll(p.Text, project, "")) != canRestrict {
		t.Errorf("wrong restricted option: %q", p.Text)
	}
}

func TestDefaultApproval(t *testing.T) {
	h := requestFixture(t)
	l := h.launch()
	s := h.execute(t, l)
	event, err := s.Recv()
	checkRequest(t, err)
	p := event.GetPrompt()
	requireTrustScope(t, p, h.owner.Path, true)
	requireNotices(t, p,
		`T trusts (this |the )?project and (allows|approves|grants) (only )?(these|the following|listed) defaults now and for future (requests|launches|runs)`,
		`trust public Mac CA (certificates|roots) for (eligible|supported) build downloads and (in the workspace|workspace use)`,
		`use (your )?Mac( s)? Git (user )?name and email as workspace defaults`,
		`allow outbound IPv4 (connections |traffic )?by default subject to built in exclusions`,
		`R (once )?skips global and project settings automatic (Mac|Host) imports and the (project )?recipe`,
		`project (files )?(stay|stays|remain|remains) writable outbound (traffic )?allowed by default (subject to )?built in exclusions`)
	launchDecision(t, s, p.Id, host.Decision_TRUST)
	_, err = s.Recv()
	r := h.resolved(t, err)
	if r.plan.Restricted || !r.plan.TrustHostCAs || !r.plan.WantsGit(nil) || r.plan.Network.Default != "allow" {
		t.Fatal("combined decision did not enable the disclosed defaults")
	}
	_, err = h.execute(t, l).Recv()
	h.resolved(t, err)

	putRequestFile(t, h.owner.Path+"/.sbx/config.yaml", "env: [TOKEN]\nssh: {forward_agent: true}")
	l.Forward, l.Reverse = []uint32{8080}, []uint32{8020}
	s = h.execute(t, l)
	grant := nextReview(t, s, host.Prompt_HOST_ACCESS, "TOKEN", "SSH_AUTH_SOCK", "127.0.0.1:8080", "host.sbx:8020")
	launchDecision(t, s, grant, host.Decision_CANCEL)
	_, err = s.Recv()
	requireRejected(t, err)
}

func TestDefaultRefusal(t *testing.T) {
	for _, test := range []string{"restrict", "cancel", "wrong-id", "wrong-choice", "lost"} {
		t.Run(test, func(t *testing.T) {
			h := requestFixture(t)
			s := h.execute(t, h.launch())
			id := nextReview(t, s, host.Prompt_PROJECT_TRUST, "Git", "IPv4")
			switch test {
			case "restrict":
				launchDecision(t, s, id, host.Decision_RESTRICT)
			case "cancel":
				launchDecision(t, s, id, host.Decision_CANCEL)
			case "wrong-id":
				launchDecision(t, s, id+"stale", host.Decision_TRUST)
			case "wrong-choice":
				launchDecision(t, s, id, host.Decision_APPROVE)
			case "lost":
				checkRequest(t, s.CloseSend())
			}
			_, err := s.Recv()
			if test == "restrict" {
				plan := h.resolved(t, err).plan
				if !plan.Restricted || plan.TrustHostCAs || plan.WantsGit(nil) {
					t.Fatal("restricted run inherited Mac defaults")
				}
			} else {
				requireRejected(t, err)
			}
			s = h.execute(t, h.launch())
			launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_CANCEL)
			_, err = s.Recv()
			requireRejected(t, err)
		})
	}
}

func TestDefaultFileReview(t *testing.T) {
	h := processFixture(t)
	checkRequest(t, os.Mkdir(h.home+"/.ssh", 0700))
	file := h.home + "/.ssh/known_hosts"
	putRequestFile(t, file, "private-marker")
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "ignored by --image")
	l := h.launch()
	l.Image = "ubuntu"
	// A retry keeps the trusted defaults but still needs approval for the file.
	for attempt := range 2 {
		s := h.execute(t, l)
		if attempt == 0 {
			id := nextReview(t, s, host.Prompt_PROJECT_TRUST, h.owner.Path, "ubuntu", "Git", "IPv4")
			launchDecision(t, s, id, host.Decision_TRUST)
		}
		expectNames(t, s, "XDG_CONFIG_HOME")
		sendValues(t, s, nil)
		grant := nextReview(t, s, host.Prompt_HOST_ACCESS, file, "/home/sandbox/.ssh/known_hosts", "read-only")
		launchDecision(t, s, grant, host.Decision_CANCEL)
		_, err := s.Recv()
		requireRejected(t, err)
	}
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
				grant := nextReviewWithNotice(t, s, host.Prompt_HOST_ACCESS,
					[]string{h.owner.Path, "Git", "TOKEN", "SSH_AUTH_SOCK", "host.sbx:8020", "127.0.0.1:8020", "except 192.0.2.19"},
					`pass (the )?Mac (variable|environment variable) TOKEN to workspace commands`,
					`allow outbound IPv4 (by default )?except 192 0 2 19 .*built in exclusions`)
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
	requireTrustScope(t, first.GetPrompt(), path, false)
	requireNotices(t, first.GetPrompt(), `build (its )?sbx Containerfile`)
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
