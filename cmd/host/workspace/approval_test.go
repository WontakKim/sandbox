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
	first := regexp.MustCompile(`\[[TRC]\]`).FindStringIndex(text)
	if first == nil {
		t.Fatal("missing trust choices")
	}
	before, choices := text[:first[0]], text[first[0]:]
	if !strings.Contains(choices, "[T]rust") || !strings.Contains(choices, "[R]") || !strings.Contains(choices, "[C]") || !strings.Contains(choices, "Enter") {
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
	text := strings.ReplaceAll(p.Text, project, "")
	requireDisclosure(t, text, `Mac project`, `/workspace`, `read[- ]write|writable`)
	requireDisclosure(t, text, `top[- ]level|root`, `\.sbx`, `build context|recipe and COPY inputs`, `read[- ]only`)
	requireDisclosure(t, text, `files?`, `Git`, `changes|edits`, `(can|may) (affect|influence)`, `(later|future) builds`)
	requireDisclosure(t, text, `review|inspect|check`, `\.sbx/config\.yaml`, `\.sbx/Containerfile`, `COPY (inputs|sources)`, `before (you )?trust(ing)?`)
	requireDisclosure(t, text, `T|trust`, `covers|includes|persists|survives`, `(future|later) changes`, `project settings`)
	requireDisclosure(t, text, `automatic rebuilds|automatically rebuild|rebuild .*automatically`, `input changes|inputs change`, `without (asking|another approval|prompting)`)
	requireDisclosure(t, text, `(other|new|additional) (Mac |host )?access`, `separate approval|approved separately`)
	requireDisclosure(t, text, `builds (can|may) (use the network|go online)`, `despite|even (if|when)`, `workspace (network )?rules`)
	if regexp.MustCompile(`\bR\b`).MatchString(text) != canRestrict {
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
	text := strings.ReplaceAll(p.Text, h.owner.Path, "")
	// T also appears in the general trust notice, which may precede R.
	trust := regexp.MustCompile(`(?s)\bT\b[^.!?]*?\b(?i:defaults)\b.*?(\bR\b|$)`).FindString(text)
	requireDisclosure(t, trust, `T`, `trusts? (this |the )?project|project (is trusted|trust)`, `approve[ds]?|allow(s|ed)?|grant(s|ed)?`,
		`(these|the following|listed|shown) defaults|defaults (listed|shown|below)`, `now|this (and|run|launch)`, `(future|later) (requests|launches|runs)`)
	requireDisclosure(t, trust, `trust(ed)?`, `public Mac CA (certificates|roots)`, `(eligible|supported) build downloads`, `workspace`)
	requireDisclosure(t, trust, `use(d)?|import(ed)?`, `Mac`, `Git`, `name`, `email`, `workspace defaults`)
	requireDisclosure(t, trust, `allow(ed)?`, `outbound IPv4`, `by default`, `built[- ]in exclusions`)

	// R shares the outbound default, but not the Mac imports.
	restricted := strings.Join(regexp.MustCompile(`(?s)\bR\b.*?(\bT\b|$)`).FindAllString(text, -1), "\n")
	requireDisclosure(t, restricted, `R`, `skips?|ignores?`, `global`, `project`, `settings`, `automatic (Mac|Host) imports`, `recipe`)
	requireDisclosure(t, restricted, `project`, `writable|read[- ]write`)
	requireDisclosure(t, restricted, `outbound`, `allow(ed)?`, `by default`, `built[- ]in exclusions`)
	macDefault := regexp.MustCompile(`(?i)\b(public Mac CA|Git (name|email))\b`)
	granted := regexp.MustCompile(`(?i)\b(trust(s|ed)?|use[ds]?|import(s|ed)?)\b`)
	excluded := regexp.MustCompile(`(?i)\b(skips?|ignores?|without|never|no|not|cannot|\w+n['’]t)\b`)
	for _, statement := range regexp.MustCompile(`[.!?]\s+|:\n`).Split(restricted, -1) {
		statement = strings.Join(strings.Fields(statement), " ")
		if macDefault.MatchString(statement) && granted.MatchString(statement) && !excluded.MatchString(statement) {
			t.Errorf("restricted run claims a Mac default: %q", statement)
		}
	}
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
