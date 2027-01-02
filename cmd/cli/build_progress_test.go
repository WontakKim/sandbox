package main

import (
	"errors"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/creack/pty"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/cli/terminal"
	"sbx/proto"
	"sbx/proto/host"
)

type buildPeer struct {
	host.UnimplementedHostServer
	respond func(host.Host_ChangeServer) error
}

func (b buildPeer) Change(s host.Host_ChangeServer) error {
	r, err := s.Recv()
	if err != nil || r.GetChange().GetBuild().GetImage() != "codex" {
		return errors.New("expected a codex build")
	}
	return b.respond(s)
}

func buildCLI(t *testing.T, respond func(host.Host_ChangeServer) error) *exec.Cmd {
	t.Helper()
	cmd := cli(t, "build", "codex")
	sibling(t, cmd, peer(t, buildPeer{respond: respond}, ""))
	return cmd
}

func sendBuild(s host.Host_ChangeServer, phase host.BuildProgress_Phase, elapsed time.Duration) error {
	p := &host.BuildProgress{Phase: phase, ElapsedNanos: elapsed.Nanoseconds()}
	return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: p}})
}

func sendBuildActivity(s host.Host_ChangeServer) error {
	p := &host.BuildProgress{Phase: host.BuildProgress_SOLVE, CompletedVertices: 7, ElapsedNanos: int64(2 * time.Second)}
	return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: p}})
}

func completeBuild(s host.Host_ChangeServer) error {
	if err := sendBuild(s, host.BuildProgress_VERIFY, 4*time.Second); err != nil {
		return err
	}
	return publishBuild(s)
}

func publishBuild(s host.Host_ChangeServer) error {
	for _, p := range []host.BuildProgress_Phase{host.BuildProgress_PUBLISH, host.BuildProgress_BUILT} {
		if err := sendBuild(s, p, 4*time.Second); err != nil {
			return err
		}
	}
	return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Built builtin/codex."}})
}

func TestBuildTerminal(t *testing.T) {
	activity, resume := make(chan struct{}), make(chan struct{})
	cmd := buildCLI(t, func(s host.Host_ChangeServer) error {
		parent := &host.BuildProgress{Phase: host.BuildProgress_REUSED, Parent: true}
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: parent}}); err != nil {
			return err
		}
		if err := sendBuild(s, host.BuildProgress_INPUTS, 0); err != nil {
			return err
		}
		if err := sendBuild(s, host.BuildProgress_SOLVE, time.Second); err != nil {
			return err
		}
		select {
		case <-activity:
		case <-s.Context().Done():
			return s.Context().Err()
		}
		if err := sendBuildActivity(s); err != nil {
			return err
		}
		select {
		case <-resume:
		case <-s.Context().Done():
			return s.Context().Err()
		}
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Progress{Progress: "Warning: review access"}}); err != nil {
			return err
		}
		return completeBuild(s)
	})
	master, slave := openPTY(t)
	size := func(cols uint16) {
		if err := pty.Setsize(master, &pty.Winsize{Rows: 20, Cols: cols}); err != nil {
			t.Fatal(err)
		}
	}
	size(40)
	cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
	cmd.Stderr = slave
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	first := readUntil(t, master, "Building image")
	second := readUntil(t, master, "Building image")
	if strings.ContainsAny(first+second, "\n%") || !strings.Contains(second, "\r") || !regexp.MustCompile(`[0-9]+\.[0-9]+s`).MatchString(second) {
		t.Fatalf("expected one refreshing line, got %q then %q", first, second)
	}
	close(activity)
	detail := readUntil(t, master, "7 steps")
	if !strings.Contains(detail, "Building image") || strings.ContainsAny(detail, "\n%/") {
		t.Fatalf("expected an in-place completion count without a total: %q", detail)
	}
	size(19)
	close(resume)
	if err := cmd.Wait(); err != nil {
		t.Fatal(err)
	}
	text := readPTYAfterExit(t, master, slave)
	before, summary, ok := strings.Cut(text, "[+]")
	if !ok || !strings.Contains(before, "Warning: review access\r\n") || strings.Contains(summary, "\x1b") {
		t.Fatalf("expected separate warning and plain summary: %q", text)
	}
	if strings.Contains(first+second, "Reused") || !strings.Contains(summary, "✔ Reused parent") {
		t.Fatalf("expected a completed parent reuse, not a timed task: %q %q", first, summary)
	}
	var edge int
	var durations []string
	for _, row := range strings.Split(strings.TrimSpace("[+]"+summary), "\r\n") {
		width := terminal.Width(row)
		if strings.Contains(row, "Reused parent") && !strings.HasSuffix(row, "s") && width < 19 {
			continue
		}
		if edge == 0 {
			edge = width
		}
		if width >= 19 || width != edge || !strings.HasPrefix(row, "[+]") && !strings.Contains(row, "✔") {
			t.Fatalf("misaligned, overflowing or unfinished summary row: %q", summary)
		}
		fields := strings.Fields(row)
		durations = append(durations, fields[len(fields)-1])
	}
	if !strings.HasPrefix(strings.Join(durations, ","), "4.0s,1.0s,3.0s,") {
		t.Fatalf("expected Host total, inputs and solve times: %q", summary)
	}
}

func TestIncompleteBuildHandoff(t *testing.T) {
	// No terminal build result. Neither an approval nor Started confirms a build.
	cmd := launchCLI(t, &runner{respond: func(s host.Host_ExecuteServer, _ *host.Launch) error {
		solve := &host.BuildProgress{Phase: host.BuildProgress_SOLVE}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_BuildProgress{BuildProgress: solve}}); err != nil {
			return err
		}
		prompt := &host.Prompt{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Share files?"}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}); err != nil {
			return err
		}
		r, err := s.Recv()
		if err != nil || r.GetDecision().GetChoice() != host.Decision_APPROVE {
			return errors.New("decision missing")
		}
		if err := started(s); err != nil {
			return err
		}
		if err := output(s, []byte("guest")); err != nil {
			return err
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{}})
	}}, "shell")
	master, slave := openPTY(t)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
	cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	prompt := readUntil(t, master, "Share files?")
	time.Sleep(550 * time.Millisecond)
	if _, err := master.WriteString("yes\n"); err != nil {
		t.Fatal(err)
	}
	err := cmd.Wait()
	text := prompt + readPTYAfterExit(t, master, slave)
	_, after, _ := strings.Cut(text, "Share files?")
	if err != nil || strings.Contains(after, "Building image") || strings.Contains(text, "✔") || !strings.HasSuffix(text, visibleClear+"guest\r\nSession ended.\r\n") {
		t.Fatalf("%v: progress over prompt or guest: %q", err, text)
	}
}

func TestBuildInterrupted(t *testing.T) {
	for _, tc := range []struct {
		outcome, summary string
		code             int
	}{
		{"interrupt", "canceled", 130},
		{"solve failure", "failed", 1},
		{"unknown phase", "not confirmed", 1},
		{"backwards clock", "not confirmed", 1},
		{"detail after solve", "not confirmed", 1},
		{"backwards after detail", "not confirmed", 1},
		{"missing completion", "not confirmed", 1},
		{"after parent", "failed", 1},
	} {
		t.Run(tc.outcome, func(t *testing.T) {
			cmd := buildCLI(t, func(s host.Host_ChangeServer) error {
				if tc.outcome == "after parent" {
					p := &host.BuildProgress{Phase: host.BuildProgress_REUSED, Parent: true}
					if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: p}}); err != nil {
						return err
					}
					return status.Error(codes.FailedPrecondition, "check inputs")
				}
				if err := sendBuild(s, host.BuildProgress_SOLVE, 0); err != nil {
					return err
				}
				switch tc.outcome {
				case "interrupt":
					<-s.Context().Done()
					return s.Context().Err()
				case "unknown phase":
					return sendBuild(s, 999, time.Second)
				case "backwards clock":
					if err := sendBuild(s, host.BuildProgress_VERIFY, 5*time.Second); err != nil {
						return err
					}
					return completeBuild(s)
				case "detail after solve":
					if err := sendBuild(s, host.BuildProgress_VERIFY, time.Second); err != nil {
						return err
					}
					if err := sendBuildActivity(s); err != nil {
						return err
					}
					return publishBuild(s)
				case "backwards after detail":
					if err := sendBuildActivity(s); err != nil {
						return err
					}
					if err := sendBuild(s, host.BuildProgress_VERIFY, time.Second); err != nil {
						return err
					}
					return publishBuild(s)
				case "missing completion":
					return sendBuild(s, host.BuildProgress_BUILT, time.Second)
				default:
					return status.Error(codes.FailedPrecondition, "check inputs")
				}
			})
			master, slave := openPTY(t)
			cmd.Stderr = slave
			cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			if tc.outcome == "interrupt" {
				readUntil(t, master, "Building image")
				if err := cmd.Process.Signal(syscall.SIGINT); err != nil {
					t.Fatal(err)
				}
			}
			err := cmd.Wait()
			text := readPTYAfterExit(t, master, slave)
			_, summary, ok := strings.Cut(text, "[+]")
			if (tc.outcome == "after parent" || tc.outcome == "missing completion") && !strings.Contains(strings.Split(summary, "\n")[0], "✘") {
				t.Errorf("marked a confirmed step as failed: %q", summary)
			}
			if cmd.ProcessState.ExitCode() != tc.code || !ok || !strings.Contains(summary, "✘") || !strings.Contains(strings.Split(summary, "\n")[0], tc.summary) || strings.Contains(summary, "Built ") {
				t.Fatalf("%v: %q", err, text)
			}
		})
	}
}

func TestBuildProgress(t *testing.T) {
	respond := func(s host.Host_ChangeServer) error {
		if err := sendBuild(s, host.BuildProgress_QUEUE, 0); err != nil {
			return err
		}
		parent := &host.BuildProgress{Phase: host.BuildProgress_REUSED, Parent: true}
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: parent}}); err != nil {
			return err
		}
		if err := sendBuild(s, host.BuildProgress_INPUTS, 0); err != nil {
			return err
		}
		if err := sendBuild(s, host.BuildProgress_SOLVE, time.Second); err != nil {
			return err
		}
		if err := sendBuildActivity(s); err != nil {
			return err
		}
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Progress{Progress: "Warning: check\x1b[2J"}}); err != nil {
			return err
		}
		return completeBuild(s)
	}
	for _, mode := range []string{"pipe", "dumb", "broken"} {
		t.Run(mode, func(t *testing.T) {
			cmd := buildCLI(t, respond)
			cmd.Env = append(cmd.Env, "TERM=xterm")
			var diag string
			switch mode {
			case "pipe":
				out, stderr := checkCLI(t, cmd, 0)
				if out != "" {
					t.Fatalf("build on stdout: %q", out)
				}
				diag = stderr
			case "dumb":
				cmd.Env = append(cmd.Env, "TERM=dumb")
				master, slave := openPTY(t)
				cmd.Stderr = slave
				if out, err := cmd.Output(); err != nil || len(out) != 0 {
					t.Fatalf("%v: %q", err, out)
				}
				diag = strings.ReplaceAll(readPTYAfterExit(t, master, slave), "\r\n", "\n")
			case "broken":
				r, w, err := os.Pipe()
				if err != nil {
					t.Fatal(err)
				}
				r.Close()
				defer w.Close()
				cmd.Stderr = w
				if out, err := cmd.Output(); err != nil || len(out) != 0 {
					t.Fatalf("broken stderr changed build result: %v %q", err, out)
				}
				return
			}
			if strings.Count(diag, "Building image") != 1 || strings.Contains(diag, "7 steps") {
				t.Fatalf("unexpected transient detail in plain output: %q", diag)
			}
			if strings.ContainsAny(diag, "\x1b\r%") || strings.Count(diag, "Built builtin/codex.") != 1 {
				t.Fatalf("expected plain, confirmed build: %q", diag)
			}
			rest := strings.ToLower(diag)
			for _, detail := range []string{"wait", "reused parent", "inputs", "building", "\nwarning: check\\x1b[2j\n", "verify", "publish", "built builtin/codex.", "4.0s"} {
				var found bool
				_, rest, found = strings.Cut(rest, detail)
				if !found {
					t.Fatalf("missing or misordered %q in %q", detail, diag)
				}
			}
		})
	}
}
