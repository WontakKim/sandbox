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
	"unicode/utf8"

	"github.com/creack/pty"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/cli/internal/termtest"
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

func timedBuildTerminal(t *testing.T, columns uint16, noColor bool) string {
	t.Helper()
	cmd := buildCLI(t, func(s host.Host_ChangeServer) error {
		for _, frame := range []struct {
			phase   host.BuildProgress_Phase
			elapsed time.Duration
		}{
			{host.BuildProgress_INPUTS, 0},
			{host.BuildProgress_SOLVE, 2500 * time.Millisecond},
			{host.BuildProgress_VERIFY, 62500 * time.Millisecond},
			{host.BuildProgress_PUBLISH, 63 * time.Second},
			{host.BuildProgress_BUILT, 65 * time.Second},
		} {
			if err := sendBuild(s, frame.phase, frame.elapsed); err != nil {
				return err
			}
		}
		return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Built 界界\x1b[2J" + strings.Repeat("界", 12)}})
	})
	master, slave := openPTY(t)
	if err := pty.Setsize(master, &pty.Winsize{Rows: 20, Cols: columns}); err != nil {
		t.Fatal(err)
	}
	cmd.Env = append(cmd.Env, "TERM=xterm")
	if noColor {
		cmd.Env = append(cmd.Env, "NO_COLOR=1")
	}
	cmd.Stderr = slave
	if out, err := cmd.Output(); err != nil || len(out) != 0 {
		t.Fatalf("build: %v, stdout %q", err, out)
	}
	return readPTYAfterExit(t, master, slave)
}

var elapsedText = regexp.MustCompile(`-?(?:\d+ *m *)?\d*\.?\d+ *[numµμ]?s\b`)
var eraseLine = regexp.MustCompile(`\x1b\[[02]?K`)

func rowElapsed(t *testing.T, summary, label string) time.Duration {
	t.Helper()
	_, rest, ok := strings.Cut(summary, label)
	row, _, _ := strings.Cut(rest, "\n")
	value := elapsedText.FindString(row)
	elapsed, err := time.ParseDuration(strings.Join(strings.Fields(value), ""))
	if !ok || err != nil {
		t.Fatalf("missing duration on %q in %q", label, summary)
	}
	return elapsed
}

func TestBuildElapsed(t *testing.T) {
	text := timedBuildTerminal(t, 36, true)
	_, summary, ok := strings.Cut(text, "[+]")
	if !ok || strings.Contains(eraseLine.ReplaceAllString(text, ""), "\x1b") || strings.Contains(summary, "\x1b") {
		t.Fatalf("expected plain summary: %q", text)
	}
	for label, want := range map[string]time.Duration{
		"Built ":                65 * time.Second,
		"Preparing inputs":      2500 * time.Millisecond,
		"Building image":        time.Minute,
		"Verifying build stage": 500 * time.Millisecond,
		"Publishing image":      2 * time.Second,
	} {
		if got := rowElapsed(t, summary, label); got != want {
			t.Errorf("%s took %v, want %v", label, got, want)
		}
	}
}

func TestBuildMinuteDisplay(t *testing.T) {
	text := timedBuildTerminal(t, 36, true)
	active, summary, _ := strings.Cut(text, "[+]")
	minutes := regexp.MustCompile(`\b0*[1-9]\d* *m *[0-5]?\d(?:\.\d+)? *s\b`)
	if !minutes.MatchString(active) {
		t.Errorf("missing minutes and seconds during long build: %q", active)
	}
	for _, label := range []string{"Building image", "Built "} {
		_, rest, _ := strings.Cut(summary, label)
		row, _, _ := strings.Cut(rest, "\n")
		if !minutes.MatchString(row) {
			t.Errorf("missing minutes and seconds for %s: %q", label, summary)
		}
	}
}

func requireProgressStyle(t *testing.T, text, token string, want termtest.Style) {
	t.Helper()
	plain, styles := termtest.Styles(t, text)
	start := strings.Index(plain, token)
	if start < 0 || token == "" {
		t.Fatalf("missing %q in %q", token, text)
	}
	for i := range token {
		if styles[start+i] != want {
			t.Errorf("want %+v on %q in %q", want, token, text)
			return
		}
	}
}

func TestBuildStyles(t *testing.T) {
	text := timedBuildTerminal(t, 36, false)
	plain, styles := termtest.Styles(t, text)
	first, _, _ := strings.Cut(plain, "Preparing inputs")
	spinner := strings.TrimSpace(eraseLine.ReplaceAllString(first, ""))
	requireProgressStyle(t, text, spinner, termtest.Style{Color: 36})
	requireProgressStyle(t, text, "[+]", termtest.Style{Bold: true, Color: 36})
	requireProgressStyle(t, text, "Built", termtest.Style{Bold: true, Color: 36})
	requireProgressStyle(t, text, "✔", termtest.Style{Color: 32})
	active, receipt, _ := strings.Cut(plain, "[+]")
	if !elapsedText.MatchString(active) || !elapsedText.MatchString(receipt) {
		t.Fatalf("expected elapsed times during and after build: %q", text)
	}
	for _, span := range elapsedText.FindAllStringIndex(plain, -1) {
		for i := span[0]; i < span[1]; i++ {
			if plain[i] != ' ' && !styles[i].Dim {
				t.Fatalf("expected dim duration %q in %q", plain[span[0]:span[1]], text)
			}
		}
	}
}

func TestBuildLayout(t *testing.T) {
	for _, columns := range []uint16{2, 5, 19, 36} {
		text := timedBuildTerminal(t, columns, false)
		plain, _ := termtest.Styles(t, text)
		plain = eraseLine.ReplaceAllString(plain, "")
		for _, line := range strings.Split(plain, "\r") {
			line = strings.TrimPrefix(line, "\n")
			if !utf8.ValidString(line) || strings.ContainsAny(line, "\x1b\n") || terminal.Width(line) >= int(columns) {
				t.Fatalf("broken or wrapping line at %d columns: %q", columns, text)
			}
		}
		if columns >= 19 {
			_, receipt, ok := strings.Cut(plain, "[+]")
			_, unstyled, _ := strings.Cut(timedBuildTerminal(t, columns, true), "[+]")
			if !ok || receipt != unstyled || columns == 36 && !strings.Contains(receipt, `Built 界界\x1b[2J`) {
				t.Fatalf("colored receipt changed visible text at %d columns: %q vs %q", columns, receipt, unstyled)
			}
		}
	}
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
	if strings.ContainsAny(first+second, "\n%") || !strings.Contains(second, "\r") || !elapsedText.MatchString(second) {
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
	for _, row := range strings.Split(strings.TrimSpace("[+]"+summary), "\r\n") {
		width := terminal.Width(row)
		if strings.Contains(row, "Reused parent") {
			if elapsedText.MatchString(row) || width >= 19 {
				t.Fatalf("timed or overflowing reuse row: %q", row)
			}
			continue
		}
		if edge == 0 {
			edge = width
		}
		if width >= 19 || width != edge || !strings.HasPrefix(row, "[+]") && !strings.Contains(row, "✔") {
			t.Fatalf("misaligned, overflowing or unfinished summary row: %q", summary)
		}
	}
	// Labels can be truncated after the resize. Activity must not restart the solve timer.
	if rowElapsed(t, summary, "Built") != 4*time.Second || rowElapsed(t, summary, "Prepar") != time.Second ||
		rowElapsed(t, summary, "Buildi") != 3*time.Second {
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
	before, guest := splitHandoff(t, text)
	_, after, found := strings.Cut(before, "Share files?")
	if err != nil || !found || strings.Contains(after, "Building image") || strings.Contains(text, "✔") || guest != "guest\r\nSession ended.\r\n" {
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
			respond := func(s host.Host_ChangeServer) error {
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
			}
			if tc.outcome == "solve failure" || tc.outcome == "after parent" {
				cmd := buildCLI(t, respond)
				cmd.Env = append(cmd.Env, "TERM=xterm")
				text := terminalDiagnostic(t, cmd, tc.code, "check inputs")
				requireProgressStyle(t, text, "✘", termtest.Style{Color: 31})
				if tc.outcome == "after parent" {
					requireProgressStyle(t, text, "Build failed", termtest.Style{Bold: true, Color: 36})
					requireProgressStyle(t, text, "✔", termtest.Style{Color: 32})
				}
			}
			cmd := buildCLI(t, respond)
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
			if cmd.ProcessState.ExitCode() != tc.code || !ok || !strings.Contains(strings.Split(summary, "\n")[0], tc.summary) || strings.Contains(summary, "Built ") {
				t.Fatalf("%v: %q", err, text)
			}
			if tc.outcome == "interrupt" {
				if strings.ContainsAny(summary, "✘✔") || !strings.Contains(summary, "Building image") {
					t.Fatalf("canceled stage marked as failed or completed: %q", summary)
				}
			} else if !strings.Contains(summary, "✘") {
				t.Fatalf("missing failure indicator: %q", summary)
			}
		})
	}
}

func TestBuildPublicationError(t *testing.T) {
	const uncertain = "Image index replaced, but disk sync was not confirmed. Check sbx images before trying again."
	for _, command := range []string{"build", "shell"} {
		t.Run(command, func(t *testing.T) {
			failure := status.Error(codes.FailedPrecondition, uncertain)
			var cmd *exec.Cmd
			if command == "build" {
				cmd = buildCLI(t, func(s host.Host_ChangeServer) error {
					if err := sendBuild(s, host.BuildProgress_PUBLISH, time.Second); err != nil {
						return err
					}
					return failure
				})
			} else {
				cmd = launchCLI(t, &runner{respond: func(s host.Host_ExecuteServer, _ *host.Launch) error {
					p := &host.BuildProgress{Phase: host.BuildProgress_PUBLISH}
					if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_BuildProgress{BuildProgress: p}}); err != nil {
						return err
					}
					return failure
				}}, command)
			}
			master, slave := openPTY(t)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
			cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
			err := cmd.Run()
			text := readPTYAfterExit(t, master, slave)
			_, summary, ok := strings.Cut(text, "[+]")
			header, _, _ := strings.Cut(summary, "\n")
			if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 1 || !strings.Contains(text, uncertain) {
				t.Fatalf("expected Host diagnostic and exit 1, got %v: %q", err, text)
			}
			if !ok || !strings.Contains(header, "not confirmed") || !strings.Contains(summary, "✘") || strings.Contains(summary, "Build failed") || strings.Contains(summary, "Built ") {
				t.Fatalf("expected an unconfirmed publication: %q", text)
			}
		})
	}
	for _, tc := range []struct {
		name, diagnostic, receipt string
		parent                    bool
	}{
		{"cleanup", "Image built but storage cleanup failed. Check sbx images.", "error", false},
		{"after parent", "check inputs", "Build failed", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cmd := buildCLI(t, func(s host.Host_ChangeServer) error {
				for _, phase := range []host.BuildProgress_Phase{host.BuildProgress_PUBLISH, host.BuildProgress_BUILT} {
					p := &host.BuildProgress{Phase: phase, Parent: tc.parent, ElapsedNanos: int64(time.Second)}
					if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: p}}); err != nil {
						return err
					}
				}
				return status.Error(codes.FailedPrecondition, tc.diagnostic)
			})
			cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
			text := terminalDiagnostic(t, cmd, 1, tc.diagnostic)
			_, summary, ok := strings.Cut(text, "[+]")
			header, _, _ := strings.Cut(summary, "\n")
			if !ok || !strings.Contains(header, tc.receipt) || strings.Contains(summary, "Build failed") != tc.parent || strings.Contains(summary, "Built ") {
				t.Fatalf("expected %q after confirmed publication: %q", tc.receipt, text)
			}
			if !strings.Contains(header, "✘") || !strings.Contains(summary, "✔") {
				t.Fatalf("marked a confirmed stage as failed: %q", text)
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
			if rowElapsed(t, diag, "Built builtin/codex.") != 4*time.Second {
				t.Fatalf("expected Host total: %q", diag)
			}
			rest := strings.ToLower(diag)
			for _, detail := range []string{"wait", "reused parent", "inputs", "building", "\nwarning: check\\x1b[2j\n", "verify", "publish", "built builtin/codex."} {
				var found bool
				_, rest, found = strings.Cut(rest, detail)
				if !found {
					t.Fatalf("missing or misordered %q in %q", detail, diag)
				}
			}
		})
	}
}
