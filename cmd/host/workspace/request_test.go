package workspace

import (
	"context"
	"io"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	oci "github.com/opencontainers/image-spec/specs-go/v1"
	"google.golang.org/grpc/test/bufconn"

	"sbx/cmd/host/config"
	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/proto"
	"sbx/proto/guest"
	"sbx/proto/host"
)

type requestHost struct {
	host.UnimplementedHostServer
	home       string
	store      *state.Store
	owner      state.Workspace
	selected   *oci.ImageConfig
	onSelected func()
	ready      chan *requestResult
}

type requestResult struct {
	*request
	access  *config.Access
	process *guest.Process
}

func (h *requestHost) Change(stream host.Host_ChangeServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	r, err := resolveBuild(h.home, h.store, frame.GetChange().GetBuild(), stream)
	if err == nil {
		h.ready <- &requestResult{request: r}
	}
	return err
}

func checkRequest(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func requestFixture(t *testing.T) *requestHost {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	checkRequest(t, err)
	home := root + "/home"
	checkRequest(t, os.Mkdir(home, 0700))
	checkRequest(t, os.Mkdir(root+"/project", 0700))
	store, err := state.Open(home)
	checkRequest(t, err)
	owner, err := store.Resolve(root + "/project")
	checkRequest(t, err)
	return &requestHost{home: home, store: store, owner: owner, ready: make(chan *requestResult, 1)}
}

func (h *requestHost) connect(t *testing.T) (context.Context, host.HostClient) {
	t.Helper()
	s, err := host.NewServer(h.owner.ID, "test-run", h)
	checkRequest(t, err)
	listener := bufconn.Listen(65536)
	go s.Serve(listener)
	t.Cleanup(s.Stop)
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return listener.DialContext(ctx) })
	checkRequest(t, err)
	t.Cleanup(func() { conn.Close() })
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	t.Cleanup(cancel)
	return ctx, host.NewHostClient(conn)
}

func (h *requestHost) build(t *testing.T, b *host.Build) host.Host_ChangeClient {
	t.Helper()
	ctx, client := h.connect(t)
	stream, err := client.Change(ctx)
	checkRequest(t, err)
	change := &host.Change{OperationId: "9716e71ba23f145ba23f145ba23f145b", Action: &host.Change_Build{Build: b}}
	checkRequest(t, stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
	return stream
}

func (h *requestHost) resolved(t *testing.T, err error) *requestResult {
	t.Helper()
	if err != io.EOF {
		t.Fatalf("expected successful preparation, got %v", err)
	}
	select {
	case r := <-h.ready:
		return r
	default:
		t.Fatal("no prepared request")
		return nil
	}
}

func (h *requestHost) Execute(stream host.Host_ExecuteServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	r, err := resolveLaunch(h.home, h.store, h.owner, frame.GetLaunch(), stream)
	if err != nil {
		return err
	}
	result := &requestResult{request: r}
	if h.selected != nil {
		if h.onSelected != nil {
			h.onSelected()
		}
		result.access, result.process, err = r.prepareProcess(*h.selected)
		if err != nil {
			return err
		}
	}
	h.ready <- result
	return nil
}

func (h *requestHost) launch() *host.Launch {
	return &host.Launch{OperationId: "0102030405060708090a0b0c0d0e0f10", Workspace: h.owner.Path, Command: host.Launch_RUN}
}

func (h *requestHost) execute(t *testing.T, l *host.Launch) host.Host_ExecuteClient {
	t.Helper()
	ctx, client := h.connect(t)
	s, err := client.Execute(ctx)
	checkRequest(t, err)
	checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: l}}))
	return s
}

func nextReview(t *testing.T, s host.Host_ExecuteClient, kind host.Prompt_Kind, details ...string) string {
	t.Helper()
	return nextReviewWithNotice(t, s, kind, details)
}

func nextReviewWithNotice(t *testing.T, s host.Host_ExecuteClient, kind host.Prompt_Kind, exact []string, notices ...string) string {
	t.Helper()
	event, err := s.Recv()
	checkRequest(t, err)
	prompt := event.GetPrompt()
	requireReview(t, prompt, kind, exact...)
	requireNotices(t, prompt, notices...)
	return prompt.Id
}

func requireNotices(t *testing.T, prompt *host.Prompt, notices ...string) {
	t.Helper()
	words := regexp.MustCompile(`[^a-zA-Z0-9]+`).ReplaceAllString(prompt.Text, " ")
	for _, notice := range notices {
		if !regexp.MustCompile(`(?i)\b` + notice + `\b`).MatchString(words) {
			t.Errorf("review missing %q: %q", notice, prompt.Text)
		}
	}
}

// Keep the terms together in one affirmative disclosure, in either order.
func requireDisclosure(t *testing.T, text string, terms ...string) {
	t.Helper()
	statements := regexp.MustCompile(`[.!?]\s+|:\n`).Split(text, -1)
	negated := regexp.MustCompile(`(?i)\b(never|not|cannot|no longer|\w+n['’]t)\b`)
	statements = slices.DeleteFunc(statements, negated.MatchString)
	for i, s := range statements {
		statements[i] = strings.Join(strings.Fields(s), " ")
	}
	for _, term := range terms {
		pattern := regexp.MustCompile(`(?i)(^|[^\w-])(` + term + `)\b`)
		statements = slices.DeleteFunc(statements, func(s string) bool { return !pattern.MatchString(s) })
	}
	if len(statements) == 0 {
		t.Errorf("missing affirmative disclosure about %q in %q", terms, text)
	}
}

func launchDecision(t *testing.T, s host.Host_ExecuteClient, id string, choice host.Decision_Choice) {
	t.Helper()
	d := &host.Decision{PromptId: id, Choice: choice}
	checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Decision{Decision: d}}))
}

func TestLaunchScope(t *testing.T) {
	h := requestFixture(t)
	l := h.launch()
	l.Workspace = h.home + "/alias"
	checkRequest(t, os.Symlink(h.owner.Path, l.Workspace))
	putRequestFile(t, h.home+"/.sbx/config.yaml", "default_image: ruby\nenv: [TOKEN]")
	s := h.execute(t, l)
	id := nextReview(t, s, host.Prompt_PROJECT_TRUST, h.owner.Path, "/workspace", "read-write", ".sbx", "read-only")
	launchDecision(t, s, id, host.Decision_RESTRICT)
	_, err := s.Recv()
	r := h.resolved(t, err)
	if r.workspace != h.owner || !r.plan.Restricted || r.plan.Image != "ubuntu" || r.plan.TrustHostCAs || len(r.plan.Imports()) != 0 {
		t.Fatal("restricted run leaked automatic inputs")
	}
	if info, err := os.Lstat(h.owner.Path + "/.sbx"); err != nil || !info.IsDir() {
		t.Fatal("missing real project .sbx", err)
	}
	putRequestFile(t, h.owner.Path+"/.sbx/config.yaml", "bad: settings")
	putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\n")
	l.NoConfig, l.Image = true, "pi"
	s = h.execute(t, l)
	event, err := s.Recv()
	checkRequest(t, err)
	p := event.GetPrompt()
	requireReview(t, p, host.Prompt_PROJECT_TRUST, h.owner.Path, "pi", "--no-config")
	requireNoConfigDisclosure(t, p, true)
	launchDecision(t, s, p.Id, host.Decision_TRUST)
	_, err = s.Recv()
	r = h.resolved(t, err)
	if r.plan.Restricted || r.plan.Image != "pi" || r.plan.WorkspaceImage || r.plan.TrustHostCAs {
		t.Fatal("wrong --no-config scope")
	}
	s = h.execute(t, l)
	_, err = s.Recv()
	h.resolved(t, err)
}

func requireNoConfigDisclosure(t *testing.T, p *host.Prompt, canRestrict bool) {
	t.Helper()
	requireDisclosure(t, p.Text, `--no-config`, `skips?|ignores?`, `global`, `project`, `settings|files`, `outbound (restrictions|limits)`)
	requireDisclosure(t, p.Text, `skips?|ignores?`, `automatic (host|Mac) imports`, `project recipe`)
	requireDisclosure(t, p.Text, `outbound (connections|IPv4|traffic)`, `allow(ed)?`, `by default`, `built[- ]in exclusions`)
	requireNotices(t, p, `(not|isn t) (a )?restricted (run|launch)`, `trust checks still apply|(not|doesn t) (bypass|skip) trust checks`)
	requireDisclosure(t, p.Text, `T`, `trust(s|ed)?`, `(future|later) configured (requests|launches|runs)`)
	if canRestrict {
		requireDisclosure(t, p.Text, `R`, `skips?|ignores?`, `same (items|settings)`, `without (saving )?trust`)
	}
	for _, term := range []string{`global`, `built[- ]in exclusions`} {
		if len(regexp.MustCompile(`(?i)\b`+term+`\b`).FindAllString(p.Text, -1)) > 1 {
			t.Errorf("duplicate --no-config disclosure about %q: %q", term, p.Text)
		}
	}
}

func TestNoConfigReview(t *testing.T) {
	for _, ports := range [][]uint32{nil, {8080}} {
		h := requestFixture(t)
		l := h.launch()
		l.NoConfig, l.Forward = true, ports
		event, err := h.execute(t, l).Recv()
		checkRequest(t, err)
		p := event.GetPrompt()
		requireTrustScope(t, p, h.owner.Path, len(ports) == 0)
		requireNoConfigDisclosure(t, p, len(ports) == 0)
		requireCompactRows(t, strings.ReplaceAll(p.Text, h.owner.Path, "/example"))
	}
}

func TestLaunchPolicy(t *testing.T) {
	h := requestFixture(t)
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	putRequestFile(t, h.home+"/.sbx/config.yaml", "default_image: ruby\nnetwork: {forward: [3000], reverse: [4040]}")
	putRequestFile(t, h.owner.Path+"/.sbx/config.yaml", `default_image: pi
network:
  default: deny
  rules: [{allow: 192.0.2.15}, {deny: 192.0.2.10}]
  reverse: [1024]
`)
	l := h.launch()
	l.Forward = []uint32{65535, 65535}
	s := h.execute(t, l)
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
	event, err := s.Recv()
	checkRequest(t, err)
	grant := event.GetPrompt()
	requireReview(t, grant, host.Prompt_HOST_ACCESS, h.owner.Path, "192.0.2.15", "127.0.0.1:65535", "host.sbx:1024", "127.0.0.1:1024")
	// Start a new statement at each TCP grant, but keep its wrapped lines.
	grants := regexp.MustCompile(`(?im)^.*\bTCP\b`).ReplaceAllString(grant.Text, ". $0")
	const to = `( *(→|->) *| (forwards? |connects? )?to )`
	requireDisclosure(t, grants, `TCP`, `127\.0\.0\.1:65535`+to+`(the )?(workspace|guest) port 65535`, `(any|all) local Mac clients?`)
	requireDisclosure(t, grants, `TCP`, `(workspace|guest) host\.sbx:1024`+to+`(the )?Mac 127\.0\.0\.1:1024`)
	requireDisclosure(t, grant.Text, `allow(ed)?`, `outbound IPv4:? (to )?192\.0\.2\.15`, `built[- ]in exclusions`)
	requireDisclosure(t, grant.Text, `allow|approve|grant`, `access`, `now`, `future (requests|launches|runs)`)
	requireCompactRows(t, strings.ReplaceAll(grant.Text, h.owner.Path, "/example"))
	launchDecision(t, s, grant.Id, host.Decision_APPROVE)
	_, err = s.Recv()
	r := h.resolved(t, err)
	policy := r.policy()
	rules := []network.Rule{{Action: "allow", Address: "192.0.2.15"}, {Action: "deny", Address: "192.0.2.10"}}
	if r.plan.Image != "pi" || policy.Default != "deny" || !slices.Equal(policy.Rules, rules) || !slices.Equal(policy.Forward, []uint16{65535}) || !slices.Equal(policy.Reverse, []uint16{1024}) {
		t.Fatalf("unexpected selection %s, policy %+v", r.plan.Image, policy)
	}
	putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\n")
	s = h.execute(t, l)
	_, err = s.Recv()
	if !h.resolved(t, err).plan.WorkspaceImage {
		t.Fatal("ignored trusted project recipe")
	}
	l.Image = "ubuntu"
	l.Reverse = []uint32{5000}
	s = h.execute(t, l)
	reverse := nextReview(t, s, host.Prompt_HOST_ACCESS, "host.sbx:5000")
	launchDecision(t, s, reverse, host.Decision_APPROVE)
	_, err = s.Recv()
	r = h.resolved(t, err)
	if r.plan.WorkspaceImage || r.plan.Image != "ubuntu" || !slices.Equal(r.policy().Reverse, []uint16{5000}) {
		t.Fatal("missed explicit overrides")
	}
}

func TestRestrictedLaunchStillNeedsSettingsDirectory(t *testing.T) {
	h := requestFixture(t)
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	s := h.execute(t, h.launch())
	id := nextReview(t, s, host.Prompt_PROJECT_TRUST)
	checkRequest(t, os.Remove(h.owner.Path+"/.sbx"))
	launchDecision(t, s, id, host.Decision_RESTRICT)
	_, err := s.Recv()
	requireRejected(t, err)
}

func TestInvalidLaunch(t *testing.T) {
	h := requestFixture(t)
	t.Chdir(h.owner.Path)
	for name, mutate := range map[string]func(*host.Launch){
		"relative":           func(l *host.Launch) { l.Workspace = "." },
		"empty-id":           func(l *host.Launch) { l.OperationId = "" },
		"long-id":            func(l *host.Launch) { l.OperationId = strings.Repeat("a", 257) },
		"wrong-command":      func(l *host.Launch) { l.Command = 42 },
		"empty-exec":         func(l *host.Launch) { l.Command = host.Launch_EXEC },
		"empty-program":      func(l *host.Launch) { l.Command = host.Launch_EXEC; l.Args = []string{"", "ok"} },
		"invalid-args":       func(l *host.Launch) { l.Args = []string{"private-marker\x00"} },
		"bad-window":         func(l *host.Launch) { l.Terminal = &rpc.Window{Rows: 65536, Columns: 10} },
		"forward-overflow":   func(l *host.Launch) { l.Forward = []uint32{65536 + 3000} },
		"reverse-privileged": func(l *host.Launch) { l.Reverse = []uint32{22} },
		"invalid-image":      func(l *host.Launch) { l.Image = "../private-marker" },
	} {
		t.Run(name, func(t *testing.T) {
			l := h.launch()
			mutate(l)
			_, err := h.execute(t, l).Recv()
			requireRejected(t, err)
		})
	}
	if _, err := os.Stat(h.owner.Path + "/.sbx"); !os.IsNotExist(err) {
		t.Fatal("malformed launch changed project")
	}
}

func TestProjectBoundary(t *testing.T) {
	for _, test := range []string{"mismatch", "replaced", "symlink", "file"} {
		t.Run(test, func(t *testing.T) {
			h := requestFixture(t)
			l := h.launch()
			switch test {
			case "mismatch":
				l.Workspace = h.home + "/other"
				checkRequest(t, os.Mkdir(l.Workspace, 0700))
			case "replaced":
				checkRequest(t, os.Rename(l.Workspace, l.Workspace+"-old"))
				checkRequest(t, os.Mkdir(l.Workspace, 0700))
			case "symlink":
				checkRequest(t, os.Symlink(h.home, l.Workspace+"/.sbx"))
			case "file":
				putRequestFile(t, l.Workspace+"/.sbx", "private-marker")
			}
			_, err := h.execute(t, l).Recv()
			requireRejected(t, err)
			if test == "mismatch" || test == "replaced" {
				if _, err := os.Lstat(l.Workspace + "/.sbx"); !os.IsNotExist(err) {
					t.Fatal("wrote outside owned project")
				}
			}
		})
	}
}

func TestNamedBuild(t *testing.T) {
	h := requestFixture(t)
	checkRequest(t, os.WriteFile(h.home+"/.sbx/config.yaml", []byte("trust_host_cas: true\nenv: [UNAVAILABLE]"), 0600))
	for _, b := range []*host.Build{{Workspace: h.home + "/missing", Image: "ruby"}, {Image: "ubuntu", NoConfig: true}} {
		s := h.build(t, b)
		_, err := s.Recv()
		r := h.resolved(t, err)
		if r.workspace != (state.Workspace{}) || r.plan.WorkspaceImage || r.plan.Image != b.Image || r.plan.TrustHostCAs == b.NoConfig {
			t.Fatal("named build used project scope or wrong settings")
		}
	}
	s := h.build(t, &host.Build{Image: "../other"})
	if _, err := s.Recv(); err == nil || err == io.EOF {
		t.Fatal("accepted an invalid image name")
	}
}
