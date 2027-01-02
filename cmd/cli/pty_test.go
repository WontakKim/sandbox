package main

import (
	"errors"
	"io"
	"os"
	"reflect"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"sbx/proto"
	"sbx/proto/host"
)

const visibleClear = "\x1b[2J\x1b[H"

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
	for _, control := range []string{"\x1b[2J", "\x1b[3J", "\x1b[?47", "\x1b[?1047", "\x1b[?1049"} {
		if strings.Contains(text, control) {
			t.Fatalf("unexpected screen control %q in %q", control, text)
		}
	}
}

func TestTerminalHandoff(t *testing.T) { testTerminalHandoff(t, false) }

func TestBuildHandoff(t *testing.T) { testTerminalHandoff(t, true) }

func testTerminalHandoff(t *testing.T, withBuild bool) {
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
		{"options only", "run", []string{"--image", "ubuntu", "--"}, "", xterm, true},
		{"empty argument", "run", []string{"--", ""}, "", xterm, false},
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
			r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
				if withBuild {
					phases := []host.BuildProgress_Phase{host.BuildProgress_CHECK, host.BuildProgress_QUEUE, host.BuildProgress_INPUTS, host.BuildProgress_SOLVE, host.BuildProgress_VERIFY, host.BuildProgress_PUBLISH, host.BuildProgress_BUILT}
					if tc.name == "options only" {
						phases = []host.BuildProgress_Phase{host.BuildProgress_CHECK, host.BuildProgress_REUSED}
					}
					for i, phase := range phases {
						p := &host.BuildProgress{Phase: phase, ElapsedNanos: int64(i) * int64(time.Second)}
						if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_BuildProgress{BuildProgress: p}}); err != nil {
							return err
						}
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
				return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{Code: 37}})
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
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			var diag string
			if withBuild && tc.wantClear {
				// Drain progress during execution: a PTY can hold less than the full transcript.
				diag = readUntil(t, errMaster, guestStderr)
			}
			err := cmd.Wait()
			out := readPTYAfterExit(t, outMaster, outSlave) + stdout.String()
			diag += readPTYAfterExit(t, errMaster, errSlave) + stderr.String()
			if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 37 || out != guestStdout || strings.Count(diag, guestStderr) != 1 {
				t.Fatalf("%v: stdout=%q stderr=%q", err, out, diag)
			}
			if withBuild {
				if !tc.wantClear && diag != guestStderr {
					t.Fatalf("unexpected automatic progress: %q", diag)
				}
				if tc.wantClear {
					before, after, _ := strings.Cut(diag, visibleClear)
					if after != guestStderr || !strings.Contains(before, "[+]") || !strings.Contains(before, "✔") {
						t.Fatalf("progress not confined to setup: %q", diag)
					}
					if tc.name == "options only" {
						if !strings.Contains(before, "Reused") || strings.Contains(before, "Building") || strings.Contains(before, "Built") {
							t.Fatalf("incorrect reuse: %q", before)
						}
					} else if !strings.Contains(before, "Built") || !strings.Contains(before, "6.0s") {
						t.Fatalf("missing measured build result: %q", before)
					}
				}
			}
			if tc.wantClear {
				before, _, _ := strings.Cut(diag, guestStderr)
				if !strings.Contains(before, visibleClear) {
					t.Fatalf("missing visible clear before guest stderr: %q", diag)
				}
				diag = strings.Replace(diag, visibleClear, "", 1)
			}
			requireNoScreenChange(t, diag)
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
		beforeGuest, _, _ := strings.Cut(entry, "ready")
		if !strings.Contains(beforeGuest, visibleClear) {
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
		requireNoScreenChange(t, strings.Replace(entry+out, visibleClear, "", 1))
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
