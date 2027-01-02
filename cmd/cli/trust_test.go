package main

import (
	"errors"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
	"unicode"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/cli/internal/termtest"
	"sbx/proto"
	"sbx/proto/host"
)

// Require one affirmative statement, not a particular order or a collection of
// words from unrelated sentences. Keep meaningful relationships in each term.
func requireStatement(t *testing.T, text string, terms ...string) {
	t.Helper()
	statements := regexp.MustCompile(`[.!?]\s+`).Split(strings.Join(strings.Fields(text), " "), -1)
	negated := regexp.MustCompile(`(?i)\b(never|not|cannot|no longer|\w+n['’]t)\b`)
	statements = slices.DeleteFunc(statements, negated.MatchString)
	for _, term := range terms {
		pattern := regexp.MustCompile(`(?i)(^|[^\w-])(` + term + `)\b`)
		statements = slices.DeleteFunc(statements, func(s string) bool { return !pattern.MatchString(s) })
	}
	if len(statements) == 0 {
		t.Errorf("missing affirmative statement about %q in %q", terms, text)
	}
}

func requireBuildWarnings(t *testing.T, text string) {
	t.Helper()
	requireStatement(t, text, `review|inspect|check`, `(?-i:\.sbx/config\.yaml)`, `(?-i:\.sbx/Containerfile)`,
		`COPY (inputs|sources)`, `before (you )?trust(ing)?`)
	requireStatement(t, text, `builds (can|may) (use the network|go online)`, `even (if|when)|despite`, `workspace rules`, `block(ed)? outbound (connections|traffic)`)
	requireStatement(t, text, `trust (persists|covers|includes|survives)`, `(future|later) changes`, `settings`, `build inputs`)
	requireStatement(t, text, `(later|future) (launches|runs)`, `can|may`, `automatically rebuild|rebuild .*automatically|automatic rebuilds`)
}

func TestLaunchHelp(t *testing.T) {
	for _, verb := range []string{"run", "shell", "exec"} {
		t.Run(verb, func(t *testing.T) {
			out := helpOutput(t, verb, "--help")
			noConfig := regexp.MustCompile(`(?m)^[ \t]*--no-config\b.*(\n[ \t]*[^ \t\n-].*)*`).FindString(out)
			noConfig = strings.Join(strings.Fields(noConfig), " ")
			requireStatement(t, noConfig, `skips?|ignores?`, `global`, `project`, `settings`, `outbound (restrictions|limits)`, `automatic (Host|Mac) imports`)
			requireStatement(t, noConfig, `skips?|ignores?`, `project recipe`)
			requireStatement(t, noConfig, `allow(ed)?`, `outbound (connections|traffic|IPv4)`, `by default`, `built[- ]in exclusions`)
			if !regexp.MustCompile(`(?i)(not|isn't) (a )?restricted (run|launch)`).MatchString(noConfig) ||
				!regexp.MustCompile(`(?i)(not|doesn't) (bypass|skip) trust checks|trust checks still apply`).MatchString(noConfig) {
				t.Errorf("--no-config is neither a restricted run nor a trust bypass: %q", noConfig)
			}
			requireStatement(t, noConfig, `T`, `trust(s|ed)?`, `(future|later) configured (runs|launches|requests)`)

			requireStatement(t, out, `without --image|--image (is )?(omitted|unset)`, `\.sbx/Containerfile`, `only`, `trusted projects?`, `settings (are )?enabled`)
			// The fallback order determines which image runs.
			requireStatement(t, out, `settings (are )?enabled`, `no recipe|without a recipe`, `project default.*global default.*Ubuntu`)
			requireStatement(t, out, `settings (are )?disabled`, `Ubuntu`, `unless .*--image|without --image|--image overrides`)
			requireBuildWarnings(t, out)
			requireStatement(t, out, `T`, `approve[ds]?|allow(s|ed)?|grant(s|ed)?`, `only|limited to`,
				`(listed|shown|displayed) defaults|defaults (listed|shown|displayed)`, `(future|later) (requests|launches|runs)`)
			requireStatement(t, out, `other (new )?access|additional access|new access`, `separate approval|approved separately`)

			requireStatement(t, out, `--workspace`, `read[- ]write|writable`, `\.sbx (is |mounted )?read[- ]only|read[- ]only (top[- ]level )?\.sbx`)
			requireStatement(t, out, `--workspace`, `default`, `current (directory|folder)`)
			requireStatement(t, out, `--isolated`, `(fresh|new) home`)
			requireStatement(t, out, `-i|--isolated`, `project files`, `approved shares`, `kernel`, `network`, `localhost`, `shared`)
			requireStatement(t, out, `without (-i|--isolated)`, `compatible commands`, `same image`, `share(d)?`, `temporary changes`)
			requireStatement(t, out, `automatic workspace shutdown (begins|starts)|workspace (automatically shuts down|shuts down automatically)`,
				`only (when|once|after)`, `no commands (or|and no) pending launches|no pending launches (or|and no) commands`, `are left|remain`)
			requireStatement(t, out, `--forward`, `(guest|workspace) TCP port`, `127\.0\.0\.1`)
			requireStatement(t, out, `--reverse`, `(guest|workspace) processes`, `Mac loopback`, `host\.sbx`)
			requireStatement(t, out, `edits|changes`, `Mac files`, `remain|persist`)
			requireStatement(t, out, `secrets`, `arguments`, `other processes`, `see|read|visible`)
		})
	}
}

func requireConsentStyles(t *testing.T, prompt, path string, choices ...string) string {
	t.Helper()
	text, styles := termtest.Styles(t, prompt)
	beforePath, _, _ := strings.Cut(text, path)
	const marker = "◆ "
	start := strings.Index(beforePath, marker)
	if start < 0 || strings.TrimSpace(beforePath[start+len(marker):]) == "" {
		t.Fatalf("missing heading before %q: %q", path, prompt)
	}
	for i, r := range beforePath[start:] {
		if !unicode.IsSpace(r) && styles[start+i] != (termtest.Style{Bold: true, Color: 33}) {
			t.Errorf("expected bold yellow heading: %q", prompt)
			break
		}
	}
	for _, choice := range choices {
		at := strings.Index(text, choice)
		if at < 0 || slices.ContainsFunc(styles[at:at+len(choice)], func(style termtest.Style) bool {
			return style.Color != 36 || style.Dim
		}) {
			t.Errorf("missing cyan emphasis on %q: %q", choice, prompt)
		}
	}
	return text
}

func TestTrust(t *testing.T) {
	for _, tc := range []struct {
		name, answer string
		want         host.Decision_Choice
		ports        bool
	}{
		{"trust", "t\n", host.Decision_TRUST, false},
		{"restrict", "r\n", host.Decision_RESTRICT, false},
		{"default cancel", "\n", host.Decision_CANCEL, false},
		{"not yes", "yes\n", host.Decision_CANCEL, false},
		{"incomplete", "t\x04", host.Decision_CANCEL, false},
		{"port access requires trust", "r\n", host.Decision_CANCEL, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const projectPath = `"/example"`
			project := projectPath
			access := `"/data/` + strings.Repeat("long name/", 10) + `file\"with\\quotes"`
			if tc.want == host.Decision_TRUST {
				project += "\nT also allows these defaults: public Mac CA roots, Git name and email, outbound IPv4 subject to built-in exclusions."
			}
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				for _, prompt := range []*host.Prompt{
					{Id: "project", Kind: host.Prompt_PROJECT_TRUST, Text: project},
					{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: access + "\x1b[2J\r\u202e"},
				} {
					want := tc.want
					if prompt.Id == "access" {
						if tc.want != host.Decision_TRUST {
							break
						}
						want = host.Decision_APPROVE
					}
					if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}); err != nil {
						return err
					}
					msg, err := s.Recv()
					if err != nil || !prompt.IsValidReply(msg.GetDecision()) || msg.GetDecision().Choice != want {
						t.Errorf("decision %v, %v; want %v for %v", msg, err, want, prompt)
						return errors.New("wrong decision")
					}
					if want == host.Decision_CANCEL {
						return status.Error(codes.Canceled, "cancelled")
					}
				}
				if err := started(s); err != nil {
					return err
				}
				return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{}})
			}}
			cmd := launchCLI(t, r, "run")
			cmd.Env = append(cmd.Env, "TERM=xterm")
			if tc.want != host.Decision_TRUST {
				cmd.Env = append(cmd.Env, "NO_COLOR=")
			}
			if tc.ports {
				cmd.Args = append(cmd.Args, "-r", "8080")
			}
			master, slave := openPTY(t)
			cmd.Stdin, cmd.Stderr = slave, slave
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			text := readUntil(t, master, "(Enter):")
			if tc.want == host.Decision_TRUST {
				text = requireConsentStyles(t, text, projectPath, "[T]", "[R]", "[C]")
			}
			first := regexp.MustCompile(`\[[TRC]\]`).FindStringIndex(text)
			if first == nil {
				t.Fatalf("missing trust choices: %q", text)
			}
			beforeChoice, choices := text[:first[0]], text[first[0]:]
			if !strings.Contains(beforeChoice, projectPath) || strings.Contains(text, "\x1b") ||
				!strings.Contains(choices, "[T]rust") || !strings.Contains(choices, "[C]ancel") {
				t.Errorf("missing project or trust choices: %s", text)
			}
			for line := range strings.SplitSeq(project, "\n") {
				if !strings.Contains(beforeChoice, line) {
					t.Errorf("missing disclosure %q before decision: %q", line, text)
				}
			}
			if tc.want == host.Decision_TRUST {
				trustChoice := regexp.MustCompile(`\[T\][^\[]*`).FindString(choices)
				requireStatement(t, trustChoice, `approve[ds]?|allow(s|ed)?|grant(s|ed)?`,
					`(listed|shown|displayed) (access|defaults|grants)|(access|defaults|grants) (listed|shown|displayed)`)
			}
			if strings.Contains(choices, "[R]estricted once") == tc.ports ||
				tc.ports && (strings.Contains(text, "[R]") || strings.Contains(strings.ToLower(text), "restricted")) {
				t.Errorf("wrong choices: %q", text)
			}
			if _, err := master.WriteString(tc.answer); err != nil {
				t.Fatal(err)
			}
			if tc.want == host.Decision_TRUST {
				// The PTY can split the reset after [y/N] into a later read.
				// Read through the input space before checking the final style.
				prompt := readUntil(t, master, "]")
				if !strings.HasSuffix(prompt, " ") {
					prompt += readUntil(t, master, " ")
				}
				msg := requireConsentStyles(t, prompt, access, "[y/N]")
				msg = strings.ReplaceAll(msg, "\r\n", "\n")
				if !strings.Contains(msg, access) || strings.ContainsAny(msg, "\x1b\r\u202e") {
					t.Errorf("unsafe or incomplete review: %q", msg)
				}
				if _, err := master.WriteString("y\n"); err != nil {
					t.Fatal(err)
				}
			}
			err := cmd.Wait()
			if (err != nil) != (tc.want == host.Decision_CANCEL) || cmd.ProcessState.ExitCode() < 0 {
				t.Fatalf("%v", err)
			}
		})
	}
}

func TestNoPipedTrust(t *testing.T) {
	decisions := make(chan *host.Decision, 1)
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		p := &host.Prompt{Id: "project", Kind: host.Prompt_PROJECT_TRUST, Text: "Trust /example and allow defaults?"}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: p}}); err != nil {
			return err
		}
		msg, err := s.Recv()
		decisions <- msg.GetDecision()
		return err
	}}
	cmd := launchCLI(t, r, "run")
	cmd.Stdin = strings.NewReader("t\n")
	_, diag := checkCLI(t, cmd, 1)
	if !strings.Contains(diag, "terminal") {
		t.Fatal(diag)
	}
	select {
	case d := <-decisions:
		if d != nil && d.Choice != host.Decision_CANCEL {
			t.Fatalf("unexpected decision %v", d)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("trust request did not end")
	}
}

func TestInterruptBeforeStart(t *testing.T) {
	closed := make(chan struct{})
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		defer close(closed)
		p := &host.Prompt{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Share /docs?"}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: p}}); err != nil {
			return err
		}
		if m, err := s.Recv(); err == nil {
			t.Errorf("unexpected input %v", m)
		}
		return nil
	}}
	cmd := launchCLI(t, r, "run")
	master, slave := openPTY(t)
	cmd.Stdin, cmd.Stderr = slave, slave
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	readUntil(t, master, "[y/N]")
	if err := cmd.Process.Signal(os.Interrupt); err != nil {
		t.Fatal(err)
	}
	if err := cmd.Wait(); cmd.ProcessState.ExitCode() != 130 {
		t.Fatalf("interrupt: %v", err)
	}
	select {
	case <-closed:
	case <-time.After(2 * time.Second):
		t.Fatal("RPC not cancelled")
	}
}
