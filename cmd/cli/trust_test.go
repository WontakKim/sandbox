package main

import (
	"errors"
	"os"
	"regexp"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

// Keep each consequence with its condition, not just somewhere in the output.
func requireStatement(t *testing.T, text string, claims ...string) {
	t.Helper()
	text = regexp.MustCompile(`[,;:()]+`).ReplaceAllString(text, " ")
	text = strings.Join(strings.Fields(text), " ")
	text = strings.ReplaceAll(text, ". ", "\n")
	pattern := `(?im)(^| )` + strings.Join(claims, `\b.* `) + `\b`
	if !regexp.MustCompile(pattern).MatchString(text) {
		t.Errorf("missing statement about %q in %q", claims, text)
	}
}

func requireBuildWarnings(t *testing.T, text string) {
	t.Helper()
	requireStatement(t, text, "review", `(?-i:\.sbx/config\.yaml)`, `(?-i:\.sbx/Containerfile)`,
		"COPY inputs", "before", "trust(ing)?")
	requireStatement(t, text, "builds (can|may) use the network", "even if workspace rules block outbound connections")
}

func TestLaunchHelp(t *testing.T) {
	for _, verb := range []string{"run", "shell", "exec"} {
		t.Run(verb, func(t *testing.T) {
			out := helpOutput(t, verb, "--help")
			_, noConfig, found := strings.Cut(out, "--no-config")
			if !found {
				t.Fatal("missing --no-config help")
			}
			noConfig, _, _ = strings.Cut(noConfig, "\n\n")
			requireStatement(t, noConfig, "skip global and project settings", "outbound restrictions", "automatic host imports")
			requireStatement(t, noConfig, "skip the project recipe")
			requireStatement(t, noConfig, "allow outbound connections by default", "subject to built[- ]in exclusions")
			requireStatement(t, noConfig, "not a restricted run", "does not bypass trust checks")
			requireStatement(t, noConfig, "T", "trusts", "future configured (runs|launches)")
			requireStatement(t, out, "without --image", `\.sbx/Containerfile`, "only for trusted projects", "settings enabled")
			requireStatement(t, out, "settings enabled", "no recipe", "project default image", "global default", "Ubuntu")
			requireStatement(t, out, "settings disabled", "Ubuntu unless you specify --image")
			requireStatement(t, out, "trust persists", "future changes", "settings and build inputs")
			requireStatement(t, out, "later launches (can|may) automatically rebuild")
			requireStatement(t, out, "T", "(approves|allows)", "only", "(listed|shown|displayed) defaults", "future (requests|launches)")
			requireStatement(t, out, "other new access", "separate approval")
			requireBuildWarnings(t, out)
			requireStatement(t, out, "--workspace", "read-write", `\.sbx`, "read-only")
			requireStatement(t, out, "--workspace", "default", "current directory")
			requireStatement(t, out, "--isolated", "fresh home")
			requireStatement(t, out, "project files", "approved shares", "kernel", "network", "localhost", "shared")
			requireStatement(t, out, "without (-i|--isolated)", "compatible commands", "same image", "share temporary changes")
			requireStatement(t, out, "automatic workspace shutdown (begins|starts) only (when|once)", "no commands or pending launches remain")
			requireStatement(t, out, "--forward", "guest TCP port", `127\.0\.0\.1`)
			requireStatement(t, out, "--reverse", "guest processes", "Mac loopback", `host\.sbx`)
			requireStatement(t, out, "edits to Mac files remain")
			requireStatement(t, out, "secrets in arguments", "other processes can see them")
		})
	}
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
			project := `"/example"`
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
			sgr := regexp.MustCompile(`\x1b\[[0-9;]*m`)
			text := readUntil(t, master, "(Enter):")
			heading := regexp.MustCompile(`\x1b\[(1;33|33;1)m◆ [^\x1b\r\n]+\x1b\[0?m`)
			if tc.want == host.Decision_TRUST {
				if !heading.MatchString(text) {
					t.Errorf("missing bold yellow heading: %q", text)
				}
				for _, token := range []string{"[T]", "[R]", "[C]"} {
					if !regexp.MustCompile(`\x1b\[[0-9;]+m` + regexp.QuoteMeta(token)).MatchString(text) {
						t.Errorf("missing emphasis on %q: %q", token, text)
					}
				}
				text = sgr.ReplaceAllString(text, "")
			}
			beforeChoice, choices, found := strings.Cut(text, "[T]rust")
			if !found || !strings.Contains(beforeChoice, `"/example"`) || strings.Contains(text, "\x1b") || !strings.Contains(choices, "[C]ancel") {
				t.Errorf("missing project or trust choices: %s", text)
			}
			for line := range strings.SplitSeq(project, "\n") {
				if !strings.Contains(beforeChoice, line) {
					t.Errorf("missing disclosure %q before decision: %q", line, text)
				}
			}
			if tc.want == host.Decision_TRUST {
				trustChoice, _, _ := strings.Cut(choices, "[R]")
				requireStatement(t, trustChoice, "(allow|approve|grant)", `((listed|shown|displayed) (access|defaults|grants)|(access|defaults|grants) (listed|shown|displayed))`)
			}
			if strings.Contains(choices, "[R]estricted once") == tc.ports ||
				tc.ports && (strings.Contains(text, "[R]") || strings.Contains(strings.ToLower(text), "restricted")) {
				t.Errorf("wrong choices: %q", text)
			}
			if _, err := master.WriteString(tc.answer); err != nil {
				t.Fatal(err)
			}
			if tc.want == host.Decision_TRUST {
				prompt := readUntil(t, master, "[y/N]")
				msg := strings.ReplaceAll(sgr.ReplaceAllString(prompt, ""), "\r\n", "\n")
				if !heading.MatchString(prompt) || !strings.Contains(msg, access) || strings.ContainsAny(msg, "\x1b\r\u202e") {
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
