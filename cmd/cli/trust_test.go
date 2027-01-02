package main

import (
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

func requireWarnings(t *testing.T, text string, warnings ...string) {
	t.Helper()
	text = strings.Join(strings.Fields(text), " ")
	for _, warning := range warnings {
		if !strings.Contains(text, warning) {
			t.Errorf("missing %q in %q", warning, text)
		}
	}
}

func requireBuildWarnings(t *testing.T, text string) {
	t.Helper()
	requireWarnings(t, text, "Review .sbx/config.yaml", ".sbx/Containerfile and its COPY inputs",
		"future changes", "automatically rebuild", "Builds can use the network",
		"even if workspace rules block outbound connections")
}

func TestLaunchHelp(t *testing.T) {
	out, _ := checkCLI(t, cli(t, "run", "--help"), 0)
	requireWarnings(t, out, "--no-config Skip global and project settings")
	_, noConfig, _ := strings.Cut(out, "--no-config")
	noConfig, _, _ = strings.Cut(noConfig, "\n\n")
	requireWarnings(t, noConfig, "outbound restrictions", "automatic Host imports", "skip the project recipe",
		"allow outbound connections by default", "subject to built-in exclusions",
		"not a restricted run", "does not bypass trust checks")
	requireWarnings(t, out, "Without --image", ".sbx/Containerfile only for trusted projects with settings enabled",
		"With settings enabled and no recipe", "project default image, then the global default",
		"With settings disabled", "Ubuntu unless you specify --image", "before trusting")
	requireBuildWarnings(t, out)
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
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				for _, prompt := range []*host.Prompt{
					{Id: "project", Kind: host.Prompt_PROJECT_TRUST, Text: "Review /example"},
					{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Grant read access to /data?"},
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
			if tc.ports {
				cmd.Args = append(cmd.Args, "-r", "8080")
			}
			master, slave := openPTY(t)
			cmd.Stdin, cmd.Stderr = slave, slave
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			text := readUntil(t, master, "ancel (default)")
			beforeChoice, _, found := strings.Cut(text, "[T]rust")
			if !found {
				t.Errorf("missing trust choice: %s", text)
			}
			requireBuildWarnings(t, beforeChoice)
			if !tc.ports {
				requireWarnings(t, beforeChoice, "restricted run skips global and project settings",
					"automatic Host imports", "project recipe", "Project files stay writable",
					"allows outbound connections by default", "built-in exclusions")
			}
			for _, required := range []string{"/example", "settings", "future", "build inputs"} {
				if !strings.Contains(text, required) {
					t.Errorf("missing %q: %s", required, text)
				}
			}
			if strings.Contains(strings.ToLower(text), "restricted") == tc.ports {
				t.Errorf("wrong choices: %q", text)
			}
			if _, err := master.WriteString(tc.answer); err != nil {
				t.Fatal(err)
			}
			if tc.want == host.Decision_TRUST {
				if msg := readUntil(t, master, "[y/N]"); !strings.Contains(msg, "/data") {
					t.Fatal(msg)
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
