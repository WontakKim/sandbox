package main

import (
	"errors"
	"os"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/creack/pty"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

func TestBrokenDiagnostics(t *testing.T) {
	cmd := cli(t, "run", "--forward", "80")
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer w.Close()
	r.Close()
	cmd.Stderr = w
	out, err := cmd.Output()
	if cmd.ProcessState.ExitCode() != 2 || len(out) != 0 {
		t.Fatalf("want usage error, got %v and %q", err, out)
	}
}

func TestAbandonedPrompt(t *testing.T) {
	stop := make(chan struct{})
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		prompt := &host.Prompt{Id: "access", Kind: host.Prompt_HOST_ACCESS, Text: "Grant access?"}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: prompt}}); err != nil {
			return err
		}
		select {
		case <-stop:
		case <-s.Context().Done():
			return s.Context().Err()
		}
		return status.Error(codes.Aborted, "project changed; check the directory")
	}}
	master, slave := openPTY(t)
	cmd := launchCLI(t, r, "run")
	cmd.Stdin, cmd.Stderr = slave, slave
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	readUntil(t, master, "[y/N]")
	close(stop)
	err := cmd.Wait()
	if cmd.ProcessState.ExitCode() != 1 {
		t.Fatalf("expected failure without waiting for consent: %v", err)
	}
	message := readUntil(t, master, "project changed")
	if strings.Contains(message, "rpc error:") {
		t.Errorf("exposed transport details: %q", message)
	}
}

func TestResizeDuringAdmission(t *testing.T) {
	resume := make(chan struct{})
	r := &runner{respond: func(s host.Host_ExecuteServer, l *host.Launch) error {
		if l.Terminal.GetRows() != 24 {
			return errors.New("bad initial dimensions")
		}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: "Preparing image"}}); err != nil {
			return err
		}
		select {
		case <-resume:
		case <-s.Context().Done():
			return s.Context().Err()
		}
		if err := started(s); err != nil {
			return err
		}
		m, err := s.Recv()
		if err != nil || m.GetInput().GetResize().GetRows() != 48 {
			return errors.New("stale window")
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{}})
	}}
	master, slave := openPTY(t)
	if err := pty.Setsize(master, &pty.Winsize{Rows: 24, Cols: 80}); err != nil {
		t.Fatal(err)
	}
	cmd := launchCLI(t, r, "shell")
	cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	readUntil(t, master, "Preparing image")
	if err := pty.Setsize(master, &pty.Winsize{Rows: 48, Cols: 100}); err != nil {
		t.Fatal(err)
	}
	if err := cmd.Process.Signal(syscall.SIGWINCH); err != nil {
		t.Fatal(err)
	}
	close(resume)
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(3 * time.Second):
		cmd.Process.Kill()
		<-done
		t.Fatal("resize lost during admission")
	}
}
