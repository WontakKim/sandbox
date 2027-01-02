package process

import (
	"context"
	"io"
	"os"
	"strings"
	"syscall"
	"testing"
	"testing/iotest"
	"time"

	"sbx/proto"
	"sbx/proto/guest"
)

func TestSignalVersusExit(t *testing.T) {
	code := Status(syscall.WaitStatus(137 << 8))
	sig := Status(syscall.WaitStatus(9))
	if code.GetCode() != 137 || sig.GetSignal() != 9 {
		t.Fatal(code, sig)
	}
}

type stream struct {
	guest.Guest_ExecuteServer
	events []*guest.ExecuteEvent
}

func (s *stream) Send(e *guest.ExecuteEvent) error { s.events = append(s.events, e); return nil }

func (s *stream) Recv() (*guest.ExecuteRequest, error) { return nil, io.EOF }

func TestDrainAfterKill(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	s := &stream{}
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	defer w.Close()
	cleanup := false
	c := &Command{
		Stdout: r,
		Stderr: iotest.OneByteReader(strings.NewReader("err")),
		Input:  func(*rpc.Input) error { return nil },
		Wait:   func() (*rpc.Exit, error) { return Status(syscall.WaitStatus(255 << 8)), nil },
		Clean: func() error {
			cleanup = true
			if _, err := w.WriteString("last"); err != nil {
				return err
			}
			return w.Close()
		},
	}
	e, err := c.Stream(ctx, "p", s)
	if err != nil || e.GetCode() != 255 || !cleanup || len(s.events) == 0 || s.events[0].GetStarted().GetProcessId() != "p" {
		t.Fatal(s.events, e, err)
	}
	var stdout, stderr []byte
	for _, event := range s.events[1:] {
		output := event.GetOutput()
		if output.GetData() == nil {
			t.Fatalf("expected output after Started, got %v", event)
		}
		stdout = append(stdout, output.GetStdout()...)
		stderr = append(stderr, output.GetStderr()...)
	}
	if string(stdout) != "last" || string(stderr) != "err" {
		t.Fatalf("stdout=%q stderr=%q", stdout, stderr)
	}
}

func TestDisconnectKillsAndReapsOnlyCommand(t *testing.T) {
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	killed := make(chan struct{})
	cleaned := false
	c := &Command{Stdout: strings.NewReader(""), Input: func(*rpc.Input) error { return nil }, Wait: func() (*rpc.Exit, error) {
		select {
		case <-killed:
			return Status(9), nil
		case <-time.After(time.Second):
			return nil, context.DeadlineExceeded
		}
	}, Kill: func() error { close(killed); return nil }, Clean: func() error { cleaned = true; return nil }}
	e, err := c.Stream(ctx, "cancelled", &stream{})
	if err != nil || e.GetSignal() != 9 || !cleaned {
		t.Fatal(e, err)
	}
}

type brokenStream struct{ stream }

func (s *brokenStream) Send(*guest.ExecuteEvent) error { return io.ErrClosedPipe }

func TestLostStartedReplyPreservesActualWaitStatus(t *testing.T) {
	killed := make(chan struct{})
	c := &Command{Stdout: strings.NewReader(""), Wait: func() (*rpc.Exit, error) {
		select {
		case <-killed:
			return Status(9), nil
		case <-time.After(2 * time.Second):
			return nil, context.DeadlineExceeded
		}
	}, Kill: func() error { close(killed); return nil }, Clean: func() error { return nil }}
	exit, err := c.Stream(t.Context(), "p", &brokenStream{})
	if err != nil || exit.GetSignal() != 9 {
		t.Fatalf("lost execution outcome: %v %v", exit, err)
	}
}
