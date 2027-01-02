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
		readUntil(t, master, "ready")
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
		if out := readUntil(t, master, "last\n"); !strings.HasPrefix(out, "last\n") {
			t.Fatalf("translated or echoed: %q", out)
		}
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
