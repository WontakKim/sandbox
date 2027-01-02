package main

import (
	"errors"
	"io"
	"os"
	"reflect"
	"regexp"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"sbx/cmd/cli/internal/termtest"
	"sbx/proto"
	"sbx/proto/host"
)

// Erase-to-end clears the whole display only if the cursor is already home.
const cursorHome = `\x1b\[0*1?(?:;0*1?)?[Hf]`

var visibleClear = regexp.MustCompile(`\x1b\[0*2J` + cursorHome + `|` + cursorHome + `\x1b\[0*2?J`)
var screenControl = regexp.MustCompile(`\x1b\[[0-9;]*[JHf]|\x1b\[\?(?:\d+;)*0*(?:47|1047|1049)[;hl]`)

func splitHandoff(t *testing.T, text string) (string, string) {
	t.Helper()
	span := visibleClear.FindStringIndex(text)
	if span == nil {
		t.Fatalf("missing visible clear and cursor home in %q", text)
	}
	before, after := text[:span[0]], text[span[1]:]
	requireNoScreenChange(t, before)
	requireNoScreenChange(t, after)
	return before, after
}

func readPTYAfterExit(t *testing.T, master, slave *os.File) string {
	t.Helper()
	// Mark the end after Wait so even a second clear at exit is observable.
	const end = "<end-of-pty>"
	if _, err := slave.WriteString(end); err != nil {
		t.Fatal(err)
	}
	return strings.TrimSuffix(readUntil(t, master, end), end)
}

func requireNoScreenChange(t *testing.T, text string) {
	t.Helper()
	if control := screenControl.FindString(text); control != "" {
		t.Fatalf("unexpected screen control %q in %q", control, text)
	}
}

func TestTerminalHandoff(t *testing.T) { testTerminalHandoff(t, false, false, 0, "Session ended.") }

func TestBuildHandoff(t *testing.T) { testTerminalHandoff(t, true, false, 0, "Session ended.") }

func TestWorkspaceHandoff(t *testing.T) { testTerminalHandoff(t, true, true, 0, "Session ended.") }

func TestDetachHandoff(t *testing.T) {
	testTerminalHandoff(t, false, false, 3, "Detached. 3 other processes listed.")
}

func testTerminalHandoff(t *testing.T, withBuild, withWorkspace bool, others uint32, wantReceipt string) {
	const guestStderr, guestStdout = "first\x00\xff", "second\x1b[0m"
	const xterm = "TERM=xterm-256color"
	for _, tc := range []struct {
		name, command     string
		args              []string
		redirect, termEnv string
		wantClear         bool
	}{
		{"run", "run", nil, "", xterm, true},
		{"shell", "shell", nil, "", xterm, true},
		{"isolated", "shell", []string{"-i"}, "", xterm, true},
		{"options only", "run", []string{"--image", "ubuntu", "--"}, "", xterm, true},
		{"run with flag", "run", []string{"--", "--dangerously-skip-permissions"}, "", xterm, true},
		{"empty argument", "run", []string{"--", ""}, "", xterm, true},
		{"redirect with flag", "run", []string{"--", "--version"}, "stderr", xterm, false},
		{"shell command", "shell", []string{"--", "-c", "pwd"}, "", xterm, false},
		{"exec", "exec", []string{"--", "pwd"}, "", xterm, false},
		{"redirect stdin", "run", nil, "stdin", xterm, false},
		{"redirect stdout", "run", nil, "stdout", xterm, false},
		{"redirect stderr", "run", nil, "stderr", xterm, false},
		{"dumb", "run", nil, "", "TERM=dumb", false},
		{"empty TERM", "run", nil, "", "TERM=", false},
		{"unknown TERM", "run", nil, "", "TERM=unknown", false},
		{"unset TERM", "run", nil, "", "", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			shouldDelaySession := withWorkspace && tc.name == "run"
			resume := make(chan struct{})
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				if withBuild {
					phases := []host.BuildProgress_Phase{host.BuildProgress_CHECK, host.BuildProgress_QUEUE, host.BuildProgress_INPUTS, host.BuildProgress_SOLVE, host.BuildProgress_VERIFY, host.BuildProgress_PUBLISH, host.BuildProgress_BUILT}
					if tc.name == "options only" {
						phases = []host.BuildProgress_Phase{host.BuildProgress_CHECK, host.BuildProgress_REUSED}
					}
					seconds := []time.Duration{0, 1, 3, 6, 10, 15, 21}
					for i, phase := range phases {
						p := &host.BuildProgress{Phase: phase, ElapsedNanos: (seconds[i] * time.Second).Nanoseconds()}
						if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_BuildProgress{BuildProgress: p}}); err != nil {
							return err
						}
					}
				}
				if withWorkspace {
					if err := sendWorkspaceSetup(s, tc.name); err != nil {
						return err
					}
				}
				if shouldDelaySession {
					select {
					case <-resume:
					case <-s.Context().Done():
						return s.Context().Err()
					}
				}
				if err := started(s); err != nil {
					return err
				}
				first := &rpc.Output{Data: &rpc.Output_Stderr{Stderr: []byte(guestStderr)}}
				if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Output{Output: first}}); err != nil {
					return err
				}
				if err := output(s, []byte(guestStdout)); err != nil {
					return err
				}
				exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 37}}
				return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: exit}, OtherProcessCount: others})
			}}
			cmd := launchCLI(t, r, tc.command, tc.args...)
			if tc.termEnv != "" {
				cmd.Env = append(cmd.Env, tc.termEnv)
			}
			outMaster, outSlave := openPTY(t)
			errMaster, errSlave := openPTY(t)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = outSlave, outSlave, errSlave
			var stdout, stderr strings.Builder
			switch tc.redirect {
			case "stdin":
				cmd.Stdin = strings.NewReader("")
			case "stdout":
				cmd.Stdout = &stdout
			case "stderr":
				cmd.Stderr = &stderr
			}
			begin := time.Now()
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			var diag string
			if shouldDelaySession {
				// Only the opening interval is measured locally, after the final Host boundary.
				diag = readUntil(t, errMaster, "Opening session")
				time.Sleep(time.Second)
				close(resume)
			}
			if withBuild && tc.wantClear {
				// Drain progress during execution: a PTY can hold less than the full transcript.
				diag += readUntil(t, errMaster, guestStderr)
			}
			untilGuest := time.Since(begin)
			err := cmd.Wait()
			out := readPTYAfterExit(t, outMaster, outSlave) + stdout.String()
			diag += readPTYAfterExit(t, errMaster, errSlave) + stderr.String()
			if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 37 || out != guestStdout || strings.Count(diag, guestStderr) != 1 {
				t.Fatalf("%v: stdout=%q stderr=%q", err, out, diag)
			}
			if !tc.wantClear {
				if diag != guestStderr {
					t.Fatalf("unexpected lifecycle output: %q", diag)
				}
				return
			}
			before, after := splitHandoff(t, diag)
			if after != guestStderr+"\r\n"+wantReceipt+"\r\n" || strings.Contains(before, "Session ended.") || strings.Contains(before, "Detached.") {
				t.Fatalf("expected guest bytes then one receipt after the clear: %q", diag)
			}
			if !withBuild {
				return
			}
			setup, _ := termtest.Styles(t, before)
			_, summary, ok := strings.Cut(setup, "[+]")
			if !ok || !strings.Contains(summary, "✔") {
				t.Fatalf("missing setup summary: %q", setup)
			}
			if tc.name == "options only" {
				if !strings.Contains(summary, "Reused image") || strings.Contains(setup, "Building") || strings.Contains(setup, "Built") {
					t.Fatalf("incorrect reuse: %q", setup)
				}
			} else if rowElapsed(t, summary, "Built") != 21*time.Second || rowElapsed(t, summary, "Building image") != 4*time.Second {
				t.Fatalf("incorrect build or solve time: %q", summary)
			}
			if withWorkspace {
				checkWorkspaceSetup(t, setup, tc.name, untilGuest)
			}
		})
	}
}

func sendWorkspaceSetup(s host.Host_ExecuteServer, name string) error {
	// A nonzero first boundary and a gap before boot distinguish intervals from offsets.
	frames := []*host.WorkspaceProgress{
		{Phase: host.WorkspaceProgress_FILESYSTEM, ElapsedNanos: int64(2 * time.Second)},
		{Phase: host.WorkspaceProgress_PREPARED, ElapsedNanos: int64(5 * time.Second)},
		{Phase: host.WorkspaceProgress_STARTING, ElapsedNanos: int64(7 * time.Second)},
		{Phase: host.WorkspaceProgress_STARTED, ElapsedNanos: int64(15 * time.Second)},
	}
	switch name {
	case "shell":
		frames[1] = &host.WorkspaceProgress{Phase: host.WorkspaceProgress_REUSED, ElapsedNanos: int64(4 * time.Second)}
	case "options only":
		frames = []*host.WorkspaceProgress{{Phase: host.WorkspaceProgress_JOINED, ElapsedNanos: int64(9 * time.Second)}}
	}
	for _, p := range frames {
		if p.Phase == host.WorkspaceProgress_STARTED {
			p.Isolated = name == "isolated"
			p.Forward, p.Reverse = []uint32{3000, 3001}, []uint32{4123}
		}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_WorkspaceProgress{WorkspaceProgress: p}}); err != nil {
			return err
		}
	}
	return nil
}

func checkWorkspaceSetup(t *testing.T, text, name string, untilGuest time.Duration) {
	t.Helper()
	_, summary, _ := strings.Cut(text, "Workspace ready")
	if !strings.Contains(summary, "Network ready") || strings.Contains(strings.ToLower(text), "container") ||
		strings.Contains(summary, "isolated session") != (name == "isolated") {
		t.Fatalf("wrong network or session: %q", text)
	}
	opening := rowElapsed(t, summary, "Opening")
	// Allow the displayed interval to round to whole seconds.
	if opening < 0 || name == "run" && opening < time.Second || opening > untilGuest+time.Second/2 {
		t.Fatalf("unexpected opening time %v before guest at %v", opening, untilGuest)
	}
	hostTime := rowElapsed(t, text, "Workspace ready") - opening
	if name == "options only" {
		if hostTime != 9*time.Second || !strings.Contains(summary, "Joined running workspace") || strings.Contains(text, "Starting workspace") ||
			strings.Contains(text, "filesystem") || strings.Contains(text, "Monitoring") || strings.Contains(text, "Allowed") {
			t.Fatalf("incorrect running join: %q", text)
		}
		return
	}
	filesystem := 3 * time.Second
	if name == "shell" {
		filesystem = 2 * time.Second
	}
	if hostTime != 15*time.Second || rowElapsed(t, summary, "Setting up filesystem") != filesystem ||
		rowElapsed(t, summary, "Starting workspace") != 8*time.Second {
		t.Fatalf("incorrect workspace or stage time: %q", summary)
	}
	for _, want := range []string{"Monitoring forward ports: 3000, 3001", "Allowed reverse port: 4123"} {
		if !strings.Contains(summary, want) {
			t.Fatalf("missing %q: %q", want, text)
		}
	}
	if strings.Contains(text, "Reused cached filesystem") != (name == "shell") || strings.Contains(text, "Prepared filesystem") != (name != "shell") {
		t.Fatalf("incorrect cache result: %q", text)
	}
}

func TestWorkspaceInterrupted(t *testing.T) {
	for _, reason := range []string{"prompt", "interrupt", "lost", "late", "backwards", "isolation mismatch"} {
		t.Run(reason, func(t *testing.T) {
			cmd := launchCLI(t, &runner{respond: func(s host.Host_ExecuteServer, _ *host.Launch) error {
				p := &host.WorkspaceProgress{Phase: host.WorkspaceProgress_FILESYSTEM, ElapsedNanos: 1}
				frame := &host.ExecuteEvent{Frame: &host.ExecuteEvent_WorkspaceProgress{WorkspaceProgress: p}}
				if reason == "late" {
					if err := started(s); err != nil {
						return err
					}
					if err := output(s, []byte("guest")); err != nil {
						return err
					}
					return s.Send(frame)
				}
				if err := s.Send(frame); err != nil {
					return err
				}
				if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: "Warning: check settings"}}); err != nil {
					return err
				}
				switch reason {
				case "prompt":
					prompt := &host.Prompt{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Share files?"}
					if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}); err != nil {
						return err
					}
					_, err := s.Recv()
					return err
				case "interrupt":
					<-s.Context().Done()
				case "backwards", "isolation mismatch":
					w := &host.WorkspaceProgress{Phase: host.WorkspaceProgress_PREPARED}
					if reason == "isolation mismatch" {
						w.Phase, w.ElapsedNanos = host.WorkspaceProgress_JOINED, 2
					}
					return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_WorkspaceProgress{WorkspaceProgress: w}})
				}
				return nil
			}}, "shell", "-i")
			master, slave := openPTY(t)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
			cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			var text string
			code := 1
			switch reason {
			case "prompt":
				text = readUntil(t, master, "Share files?")
				if _, err := master.WriteString("\n"); err != nil {
					t.Fatal(err)
				}
			case "interrupt":
				text = readUntil(t, master, "Warning: check settings")
				if err := cmd.Process.Signal(os.Interrupt); err != nil {
					t.Fatal(err)
				}
				code = 130
			}
			err := cmd.Wait()
			text += readPTYAfterExit(t, master, slave)
			if cmd.ProcessState.ExitCode() != code || strings.Contains(text, "Session ended") || strings.Contains(text, "Network ready") || strings.Contains(text, "Build") {
				t.Fatalf("unexpected startup result: %v %q", err, text)
			}
			if reason == "late" {
				before, after := splitHandoff(t, text)
				if before != "" || !strings.HasPrefix(after, "guest") || eraseLine.MatchString(text) || !strings.Contains(text, "invalid") {
					t.Fatalf("late progress after handoff: %q", text)
				}
				return
			}
			requireNoScreenChange(t, text)
			if reason == "interrupt" {
				_, receipt, _ := strings.Cut(text, "[+]")
				if strings.ContainsAny(receipt, "✘✔") || !strings.Contains(receipt, "Setting up filesystem") {
					t.Fatalf("unexpected result for canceled setup: %q", receipt)
				}
			}
			_, after, _ := strings.Cut(text, "Share files?")
			if !strings.Contains(text, "Warning: check settings\r\n") || strings.Contains(after, "filesystem") || !strings.Contains(text, "Workspace") ||
				reason == "backwards" && !strings.Contains(text, "invalid") || reason == "interrupt" && !strings.Contains(text, "canceled") {
				t.Fatalf("interrupted setup: %q", text)
			}
		})
	}
}

func TestNoHandoffBeforeStart(t *testing.T) {
	failure := &rpc.Exit{Status: &rpc.Exit_Failure{Failure: "setup failed"}}
	prompt := &host.Prompt{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Share /data?"}
	for _, tc := range []struct {
		name, diagnostic string
		event            *host.ExecuteEvent
	}{
		{"rejected", "setup failed", &host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: failure}}},
		{"missing process ID", "invalid", &host.ExecuteEvent{Frame: &host.ExecuteEvent_Started{Started: &rpc.Started{}}}},
		{"cancel", "cancel", &host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				if err := s.Send(tc.event); err != nil || tc.event.GetPrompt() == nil {
					return err
				}
				reply, err := s.Recv()
				if err != nil || reply.GetDecision().GetChoice() != host.Decision_CANCEL {
					t.Errorf("expected cancellation, got %v: %v", reply, err)
				}
				return nil
			}}
			cmd := launchCLI(t, r, "shell")
			cmd.Env = append(cmd.Env, "TERM=xterm")
			master, slave := openPTY(t)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
			if tc.event.GetPrompt() != nil {
				if _, err := master.WriteString("\n"); err != nil {
					t.Fatal(err)
				}
			}
			err := cmd.Run()
			text := readPTYAfterExit(t, master, slave)
			if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 1 || !strings.Contains(strings.ToLower(text), tc.diagnostic) {
				t.Fatalf("%v: %q", err, text)
			}
			requireNoScreenChange(t, text)
		})
	}
}

func TestSessionWarning(t *testing.T) {
	confirmed := &rpc.Exit{Status: &rpc.Exit_Code{Code: 42}}
	for _, tc := range []struct {
		exit                *rpc.Exit
		others              uint32
		receipt, diagnostic string
	}{
		{nil, 0, "", "not confirmed"},
		{&rpc.Exit{Status: &rpc.Exit_Failure{Failure: "execution failed"}}, 3, "", "execution failed"},
		{confirmed, 0, "Session ended.", ""},
		{confirmed, 1, "Detached. 1 other process listed.", ""},
		{confirmed, 2, "Detached. 2 other processes listed.", ""},
	} {
		cmd := launchCLI(t, &runner{respond: func(s host.Host_ExecuteServer, _ *host.Launch) error {
			if err := started(s); err != nil {
				return err
			}
			if err := output(s, []byte("guest\r")); err != nil {
				return err
			}
			if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: "Warning: output incomplete\x1b[2J"}}); err != nil {
				return err
			}
			if tc.exit == nil {
				return nil
			}
			return s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: tc.exit}, OtherProcessCount: tc.others})
		}}, "run")
		master, slave := openPTY(t)
		cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
		cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
		err := cmd.Run()
		before, text := splitHandoff(t, readPTYAfterExit(t, master, slave))
		if before != "" {
			t.Fatalf("unexpected output before handoff: %q", before)
		}
		prefix := "guest\r\r\n" + `Warning: output incomplete\x1b[2J` + "\r\n"
		if tc.receipt != "" {
			if cmd.ProcessState.ExitCode() != 42 || text != prefix+tc.receipt+"\r\n" {
				t.Errorf("want %q after restored warning, got %v %q", tc.receipt, err, text)
			}
		} else if cmd.ProcessState.ExitCode() != 1 || !strings.HasPrefix(text, prefix) || !strings.Contains(text, tc.diagnostic) ||
			strings.Contains(text, "Session ended.") || strings.Contains(text, "Detached.") {
			t.Errorf("unexpected warning or receipt on failure: %v %q", err, text)
		}
	}
}

func TestInteractiveTerminal(t *testing.T) {
	for _, disconnect := range []bool{false, true} {
		r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
			if l.Command != host.Launch_SHELL || l.Terminal.GetRows() != 25 || l.Terminal.GetColumns() != 80 {
				return errors.New("terminal not selected")
			}
			if err := started(s); err != nil {
				return err
			}
			if err := output(s, []byte("ready")); err != nil {
				return err
			}
			var input string
			var resized, signalled bool
			for input != "\x03" || !resized || !signalled {
				msg, err := s.Recv()
				if err != nil {
					return err
				}
				in := msg.GetInput()
				switch v := in.GetData().(type) {
				case *rpc.Input_Stdin:
					input += string(v.Stdin)
				case *rpc.Input_Resize:
					resized = v.Resize.Columns == 120 && v.Resize.Rows == 41
				case *rpc.Input_Signal:
					signalled = v.Signal == 2
				default:
					return errors.New("unexpected terminal input")
				}
			}
			if err := output(s, []byte("last\n")); err != nil {
				return err
			}
			if disconnect {
				return nil
			}
			return exited(s, &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 2}})
		}}
		cmd := launchCLI(t, r, "shell")
		cmd.Env = append(cmd.Env, "TERM=xterm", "NO_COLOR=1")
		master, slave := openPTY(t)
		fd := int(slave.Fd())
		if err := pty.Setsize(master, &pty.Winsize{Rows: 25, Cols: 80}); err != nil {
			t.Fatal(err)
		}
		before, err := term.GetState(fd)
		if err != nil {
			t.Fatal(err)
		}
		if err := unix.SetNonblock(fd, true); err != nil {
			t.Fatal(err)
		}
		// os/exec calls Fd, which can reset blocking mode on an os.OpenFile PTY.
		// Wrap a descriptor that is already nonblocking so the child inherits it.
		dup, err := unix.Dup(fd)
		if err != nil {
			t.Fatal(err)
		}
		unix.CloseOnExec(dup)
		inherited := os.NewFile(uintptr(dup), "nonblocking tty")
		t.Cleanup(func() { inherited.Close() })
		if flags, err := unix.FcntlInt(inherited.Fd(), unix.F_GETFL, 0); err != nil || flags&unix.O_NONBLOCK == 0 {
			t.Fatalf("not nonblocking at handoff: %v", err)
		}
		cmd.Stdin, cmd.Stdout, cmd.Stderr = inherited, inherited, inherited
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		entry := readUntil(t, master, "ready")
		_, afterClear := splitHandoff(t, entry)
		if afterClear != "ready" {
			t.Errorf("missing visible clear before guest stdout: %q", entry)
		}
		current, err := term.GetState(fd)
		if err != nil || reflect.DeepEqual(current, before) {
			t.Fatalf("terminal not raw: %v", err)
		}
		if err := pty.Setsize(master, &pty.Winsize{Rows: 41, Cols: 120}); err != nil {
			t.Fatal(err)
		}
		if err := cmd.Process.Signal(syscall.SIGWINCH); err != nil {
			t.Fatal(err)
		}
		if _, err := master.WriteString("\x03"); err != nil {
			t.Fatal(err)
		}
		if err := cmd.Process.Signal(os.Interrupt); err != nil {
			t.Fatal(err)
		}
		want := 130
		if disconnect {
			want = 1
		}
		if err := cmd.Wait(); cmd.ProcessState.ExitCode() != want {
			t.Fatalf("expected %d: %v", want, err)
		}
		out := readPTYAfterExit(t, master, inherited)
		if !strings.HasPrefix(out, "last\n") {
			t.Fatalf("translated or echoed: %q", out)
		}
		// Raw guest output keeps LF; restored terminal output translates LF to CRLF.
		if !disconnect && out != "last\nSession ended.\r\n" || disconnect && strings.Contains(out, "Session ended.") {
			t.Fatalf("unexpected session receipt: %q", out)
		}
		requireNoScreenChange(t, out)
		after, err := term.GetState(fd)
		if err != nil || !reflect.DeepEqual(before, after) {
			t.Fatalf("terminal not restored: %v", err)
		}
		flags, err := unix.FcntlInt(uintptr(fd), unix.F_GETFL, 0)
		if err != nil || flags&unix.O_NONBLOCK == 0 {
			t.Fatalf("nonblocking mode lost: %v", err)
		}
	}
}

func TestSignalAfterEOF(t *testing.T) {
	seen := make(chan struct{})
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		if err := started(s); err != nil {
			return err
		}
		m, err := s.Recv()
		if err != nil || m.GetInput().GetEof() == nil {
			return errors.New("missing EOF")
		}
		close(seen)
		m, err = s.Recv()
		if err != nil || m.GetInput().GetSignal() != 15 {
			return errors.New("missing SIGTERM")
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{Code: 44}})
	}}
	cmd := launchCLI(t, r, "run")
	cmd.Stdin = io.LimitReader(strings.NewReader(""), 0)
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-seen:
	case <-time.After(3 * time.Second):
		t.Fatal("no EOF")
	}
	if err := cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	if err := cmd.Wait(); cmd.ProcessState.ExitCode() != 44 {
		t.Fatalf("expected guest result: %v", err)
	}
}
