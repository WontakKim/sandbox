package main

import (
	"bytes"
	"io"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/host"
)

type manager struct {
	host.UnimplementedHostServer
	calls  atomic.Int32
	change func(host.Host_ChangeServer) error
}

func (m *manager) Change(stream host.Host_ChangeServer) error {
	m.calls.Add(1)
	r, err := stream.Recv()
	if err != nil || r.GetChange().GetOperationId() == "" || r.GetChange().GetRemove().GetImage() != "ruby" {
		return status.Error(codes.InvalidArgument, "missing selection or operation ID")
	}
	return m.change(stream)
}

func TestUnconfirmedChange(t *testing.T) {
	for _, end := range []error{nil, status.Error(codes.Unavailable, "connection lost")} {
		m := &manager{change: func(s host.Host_ChangeServer) error {
			if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Progress{Progress: "Verifying ruby"}}); err != nil {
				return err
			}
			return end
		}}
		cmd := cli(t, "cache", "remove", "ruby")
		sibling(t, cmd, peer(t, m, ""))
		out, diag := checkCLI(t, cmd, 1)
		if m.calls.Load() != 1 || out != "" || !strings.Contains(diag, "Verifying ruby") || !strings.Contains(diag, "not confirmed") {
			t.Fatalf("%q %q calls=%d", out, diag, m.calls.Load())
		}
	}
}

func openPTY(t *testing.T) (*os.File, *os.File) {
	t.Helper()
	master, slave, err := pty.Open()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { master.Close(); slave.Close() })
	return master, slave
}

func readUntil(t *testing.T, master *os.File, marker string) string {
	t.Helper()
	var b bytes.Buffer
	var data [4096]byte
	for !strings.Contains(b.String(), marker) {
		p := []unix.PollFd{{Fd: int32(master.Fd()), Events: unix.POLLIN}}
		n, err := unix.Poll(p, 4000)
		if err == unix.EINTR {
			continue
		}
		if err != nil || n == 0 {
			t.Fatalf("waiting for %q after %q: %v", marker, b.String(), err)
		}
		n, err = master.Read(data[:])
		if err != nil {
			t.Fatal(err)
		}
		b.Write(data[:n])
	}
	return b.String()
}

func TestConfirmation(t *testing.T) {
	for _, tc := range []struct {
		input string
		want  host.Decision_Choice
		code  int
	}{
		{"yes\n", host.Decision_APPROVE, 0}, {"\n", host.Decision_CANCEL, 1}, {"maybe\n", host.Decision_CANCEL, 1},
	} {
		m := &manager{change: func(s host.Host_ChangeServer) error {
			prompt := &host.Prompt{Id: "a", Kind: host.Prompt_CONFIRM, Text: "Remove ruby? The image remains.\x1b[2J"}
			if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
				return err
			}
			msg, err := s.Recv()
			if err != nil || !prompt.IsValidReply(msg.GetDecision()) || msg.GetDecision().Choice != tc.want {
				t.Errorf("reply %v, %v", msg, err)
				return status.Error(codes.InvalidArgument, "bad decision")
			}
			if tc.want == host.Decision_CANCEL {
				return status.Error(codes.Canceled, "cancelled")
			}
			return s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Removed ruby"}})
		}}
		cmd := cli(t, "cache", "remove", "ruby")
		sibling(t, cmd, peer(t, m, ""))
		master, slave := openPTY(t)
		cmd.Stdin, cmd.Stderr = slave, slave
		if err := cmd.Start(); err != nil {
			t.Fatal(err)
		}
		prompt := readUntil(t, master, "[y/N]")
		if !strings.Contains(prompt, "Remove ruby? The image remains.") || strings.Contains(prompt, "\x1b") {
			t.Fatalf("unsafe or incomplete prompt %q", prompt)
		}
		if _, err := io.WriteString(master, tc.input); err != nil {
			t.Fatal(err)
		}
		err := cmd.Wait()
		if cmd.ProcessState.ExitCode() != tc.code {
			t.Fatalf("%q: %v", tc.input, err)
		}
		if tc.code == 0 {
			readUntil(t, master, "Removed ruby")
		}
	}
}

func TestNoPipeConsent(t *testing.T) {
	for _, pipeIn := range []bool{true, false} {
		decisions := make(chan bool, 1)
		m := &manager{change: func(s host.Host_ChangeServer) error {
			p := &host.Prompt{Id: "b", Kind: host.Prompt_CONFIRM, Text: "Remove ruby?"}
			if err := s.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: p}}); err != nil {
				return err
			}
			reply, _ := s.Recv()
			decisions <- reply.GetDecision().GetChoice() == host.Decision_APPROVE
			return nil
		}}
		cmd := cli(t, "cache", "remove", "ruby")
		sibling(t, cmd, peer(t, m, ""))
		master, slave := openPTY(t)
		if pipeIn {
			cmd.Stdin, cmd.Stderr = strings.NewReader("yes\n"), slave
		} else {
			if _, err := master.WriteString("yes\n"); err != nil {
				t.Fatal(err)
			}
			cmd.Stdin = slave
		}
		if err := cmd.Run(); err == nil || m.calls.Load() != 1 {
			t.Fatalf("consent without a visible terminal: %v", err)
		}
		select {
		case yes := <-decisions:
			if yes {
				t.Error("unattended approval")
			}
		case <-time.After(3 * time.Second):
			t.Fatal("no decision")
		}
	}
}
