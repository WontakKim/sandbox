package main

import (
	"os/exec"
	"regexp"
	"strings"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

func terminalDiagnostic(t *testing.T, cmd *exec.Cmd, code int, marker string) string {
	t.Helper()
	master, slave := openPTY(t)
	cmd.Stderr = slave
	out, err := cmd.Output()
	if cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != code || len(out) != 0 {
		t.Fatalf("expected exit %d and empty stdout, got %v, %q", code, err, out)
	}
	return strings.ReplaceAll(readUntil(t, master, marker), "\r\n", "\n")
}

func TestHostWarning(t *testing.T) {
	const warning = "Warning: check ports\x1b[2J\n"
	const plain = `Warning: check ports\x1b[2J\n` + "\n"
	const guest = "Warning: \x1b[2Jfrom guest"
	r := &runner{respond: func(s host.Host_ExecuteServer, _ *host.Launch) error {
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: warning}}); err != nil {
			return err
		}
		if err := started(s); err != nil {
			return err
		}
		data := &rpc.Output{Data: &rpc.Output_Stderr{Stderr: []byte(guest)}}
		if err := s.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Output{Output: data}}); err != nil {
			return err
		}
		return exited(s, &rpc.Exit{Status: &rpc.Exit_Code{Code: 37}})
	}}
	cmd := launchCLI(t, r, "run")
	cmd.Env = append(cmd.Env, "TERM=xterm")
	out, diag := checkCLI(t, cmd, 37)
	if out != "" || diag != plain+guest {
		t.Fatalf("stdout %q, stderr %q", out, diag)
	}
	cmd = launchCLI(t, r, "run")
	cmd.Env = append(cmd.Env, "TERM=xterm")
	diag = terminalDiagnostic(t, cmd, 37, "from guest")
	yellow := regexp.MustCompile(`^\x1b\[33mWarning:\x1b\[0?m`)
	if !yellow.MatchString(diag) || yellow.ReplaceAllString(diag, "Warning:") != plain+guest {
		t.Fatalf("expected only the Host warning label in yellow, got %q", diag)
	}

	m := &manager{change: func(s host.Host_ChangeServer) error {
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Progress{Progress: warning}}); err != nil {
			return err
		}
		return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Removed ruby"}})
	}}
	cmd = cli(t, "cache", "remove", "ruby")
	sibling(t, cmd, peer(t, m, ""))
	cmd.Env = append(cmd.Env, "TERM=xterm")
	diag = terminalDiagnostic(t, cmd, 0, "Removed ruby")
	if !yellow.MatchString(diag) || yellow.ReplaceAllString(diag, "Warning:") != plain+"Removed ruby\n" {
		t.Fatalf("expected a yellow warning label before completion, got %q", diag)
	}
}

func TestDiagnosticCancellation(t *testing.T) {
	m := &manager{change: func(s host.Host_ChangeServer) error {
		prompt := &host.Prompt{Id: "a", Kind: host.Prompt_CONFIRM, Text: "Remove ruby?"}
		if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
			return err
		}
		msg, err := s.Recv()
		if err != nil || msg.GetDecision().GetChoice() != host.Decision_CANCEL {
			t.Errorf("expected cancellation, got %v, %v", msg, err)
		}
		return status.Error(codes.Canceled, "cache removal canceled")
	}}
	cmd := cli(t, "cache", "remove", "ruby")
	sibling(t, cmd, peer(t, m, ""))
	cmd.Env = append(cmd.Env, "TERM=xterm")
	master, slave := openPTY(t)
	cmd.Stdin = slave
	if _, err := master.WriteString("n\n"); err != nil {
		t.Fatal(err)
	}
	diag := terminalDiagnostic(t, cmd, 1, "\n")
	if !strings.HasSuffix(diag, "Canceled.\n") || strings.Contains(diag, "Error:") {
		t.Fatalf("expected a neutral cancellation, got %q", diag)
	}

	cmd = cli(t, "ls")
	sibling(t, cmd, `{"error":"user canceled"}`+"\n")
	out, diag := checkCLI(t, cmd, 1)
	if out != "" || diag != "Error: user canceled\n" {
		t.Fatalf("a Host message is not a local refusal: stdout %q, stderr %q", out, diag)
	}
}

func TestDiagnostic(t *testing.T) {
	r := &runner{respond: func(host.Host_ExecuteServer, *host.Launch) error {
		return status.Error(codes.Canceled, "check the directory\x1b[2J\n")
	}}
	const plain = `Error: check the directory\x1b[2J\n` + "\n"
	cmd := launchCLI(t, r, "run")
	cmd.Env = append(cmd.Env, "TERM=xterm")
	out, diag := checkCLI(t, cmd, 1)
	if out != "" || diag != plain {
		t.Fatalf("stdout %q, stderr %q", out, diag)
	}

	cmd = launchCLI(t, r, "run")
	cmd.Env = append(cmd.Env, "TERM=xterm")
	diag = terminalDiagnostic(t, cmd, 1, "\n")
	boldRed := regexp.MustCompile(`^\x1b\[(1;31|31;1|1m\x1b\[31|31m\x1b\[1)mError:\x1b\[0?m`)
	if !boldRed.MatchString(diag) || boldRed.ReplaceAllString(diag, "Error:") != plain {
		t.Fatalf("expected only the error label in bold red: %q", diag)
	}

	for _, env := range [][]string{
		nil, {"TERM="}, {"TERM=dumb"}, {"TERM=xterm", "NO_COLOR="}, {"TERM=xterm", "NO_COLOR=1"},
	} {
		cmd := launchCLI(t, r, "run")
		cmd.Env = append(cmd.Env, env...)
		if got := terminalDiagnostic(t, cmd, 1, "\n"); got != plain {
			t.Errorf("expected a plain error with %q, got %q", env, got)
		}
	}
}
