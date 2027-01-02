package guest_test

import (
	"context"
	"errors"
	"io"
	"strings"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func (e *peer) Execute(stream wire.Guest_ExecuteServer) error {
	e.calls.Add(1)
	request, err := stream.Recv()
	if err != nil {
		return err
	}
	process := request.GetProcess()
	e.pending(process.GetOperation())
	return e.execute(process, stream)
}

func process() *wire.Process {
	return &wire.Process{ContainerId: "container", ProcessId: "process", Args: []string{"cat", secret}, WorkingDirectory: "/workspace", Environment: map[string]string{"TOKEN": secret}}
}

func started(id string) *wire.ExecuteEvent {
	return &wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: id}}}
}

func final(r *wire.Result) *wire.ExecuteEvent {
	return &wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Result{Result: r}}
}

func exited(op *wire.Operation, exit *rpc.Exit) *wire.Result {
	return &wire.Result{Operation: op, Outcome: &wire.Result_Exit{Exit: exit}}
}

func TestInterruptedExecution(t *testing.T) {
	for _, reason := range []string{"eof", "early", "pending", "unknown", "cancel", "sink", "disconnect", "ack"} {
		t.Run(reason, func(t *testing.T) {
			exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}}
			cleaned := make(chan struct{})
			var original *wire.Operation
			p := &peer{execute: func(req *wire.Process, stream wire.Guest_ExecuteServer) error {
				original = req.Operation
				defer close(cleaned)
				if reason == "early" {
					return nil
				}
				if reason == "pending" {
					return stream.Send(final(pending(req.Operation)))
				}
				if err := stream.Send(started(req.ProcessId)); err != nil {
					return err
				}
				switch reason {
				case "cancel", "sink", "disconnect":
					<-stream.Context().Done()
				case "ack":
					return stream.Send(final(exited(req.Operation, exit)))
				}
				return nil
			}, query: func(ctx context.Context, op *wire.Operation) (*wire.Result, error) {
				select {
				case <-cleaned:
				case <-ctx.Done():
					t.Error("query raced a live command without cancellation")
					return nil, ctx.Err()
				}
				if !proto.Equal(op, original) {
					t.Error("wrong operation queried")
				}
				if reason == "unknown" {
					return &wire.Result{Operation: op, Outcome: &wire.Result_Unknown{Unknown: &rpc.Empty{}}}, nil
				}
				return exited(op, exit), nil
			}, ack: func(_ *wire.Operation, saved *wire.Result) error {
				if !proto.Equal(saved.GetExit(), exit) {
					t.Errorf("wrong durable exit %v", saved)
				}
				if reason == "ack" {
					return errors.New(secret)
				}
				return nil
			}}
			parent, c := connect(t, wire.Mode_RUNTIME, p)
			ctx, cancel := context.WithCancel(parent)
			defer cancel()
			var didDisconnect bool
			got, err := c.Execute(ctx, process(), make(chan *rpc.Input), func(event *wire.ExecuteEvent) error {
				if reason == "early" || reason == "pending" {
					t.Error("fabricated an event")
				}
				if reason == "disconnect" {
					if event.GetStarted().GetProcessId() != "process" {
						t.Errorf("expected Started before disconnect, got %v", event)
					}
					if err := p.connection.Close(); err != nil {
						t.Error(err)
					}
					didDisconnect = true
				}
				if reason == "cancel" {
					cancel()
				}
				if reason == "sink" {
					return errors.New(secret)
				}
				return nil
			})
			select {
			case <-cleaned:
			case <-time.After(2 * time.Second):
				t.Fatal("command stream left open")
			}
			if p.client.executions.Load() != 1 || p.calls.Load() != 1 || err != nil && strings.Contains(err.Error(), secret) {
				t.Fatalf("attempts=%d calls=%d err=%v", p.client.executions.Load(), p.calls.Load(), err)
			}
			if reason == "disconnect" {
				if !didDisconnect || p.queries.Load() != 0 || !errors.Is(err, guest.ErrInterrupted) {
					t.Fatalf("disconnected=%t queries received=%d err=%v", didDisconnect, p.queries.Load(), err)
				}
			} else if reason != "ack" && p.queries.Load() == 0 {
				t.Fatal("missing result lookup on the verified connection")
			}
			if reason == "unknown" || reason == "disconnect" {
				if got != nil || !errors.Is(err, state.ErrUnknown) || p.client.acks.Load() != 0 || p.acks.Load() != 0 ||
					errors.Is(err, guest.ErrAck) || errors.Is(err, context.Canceled) {
					t.Fatalf("exit=%v err=%v ACK attempts=%d ACKs=%d", got, err, p.client.acks.Load(), p.acks.Load())
				}
				p.pending(original)
				return
			}
			if !proto.Equal(got, exit) || p.acks.Load() != 1 || errors.Is(err, state.ErrUnknown) ||
				errors.Is(err, guest.ErrInterrupted) != (reason != "ack") || errors.Is(err, guest.ErrAck) != (reason == "ack") ||
				errors.Is(err, context.Canceled) != (reason == "cancel") {
				t.Fatalf("exit=%v err=%v ACKs=%d", got, err, p.acks.Load())
			}
		})
	}
}

func TestCancelOneCommand(t *testing.T) {
	first := make(chan struct{})
	stopped := make(chan struct{})
	p := &peer{execute: func(req *wire.Process, stream wire.Guest_ExecuteServer) error {
		if err := stream.Send(started(req.ProcessId)); err != nil {
			return err
		}
		if req.ProcessId == "first" {
			<-stream.Context().Done()
			close(stopped)
			return nil
		}
		select {
		case <-stream.Context().Done():
			return stream.Context().Err()
		case <-stopped:
			return stream.Send(final(exited(req.Operation, &rpc.Exit{Status: &rpc.Exit_Code{Code: 7}})))
		}
	}, ack: func(_ *wire.Operation, r *wire.Result) error {
		if r.GetExit().GetCode() != 7 {
			t.Error("wrong command acknowledged")
		}
		return nil
	}}
	ctx, c := connect(t, wire.Mode_RUNTIME, p)
	child, cancel := context.WithCancel(ctx)
	defer cancel()
	failed := make(chan error, 1)
	go func() {
		req := process()
		req.ProcessId = "first"
		_, err := c.Execute(child, req, make(chan *rpc.Input), func(*wire.ExecuteEvent) error { close(first); return nil })
		failed <- err
	}()
	select {
	case <-ctx.Done():
		t.Fatal("first command did not start")
	case <-first:
	}
	exit, err := c.Execute(ctx, process(), nil, func(*wire.ExecuteEvent) error { cancel(); return nil })
	select {
	case firstErr := <-failed:
		if !errors.Is(firstErr, context.Canceled) {
			t.Errorf("first command: %v", firstErr)
		}
	case <-ctx.Done():
		t.Fatal("canceled command did not return")
	}
	if err != nil || exit.GetCode() != 7 || p.calls.Load() != 2 || p.acks.Load() != 1 {
		t.Fatalf("second command: %v, %v", exit, err)
	}
}

func TestExecuteGuards(t *testing.T) {
	for _, mode := range []wire.Mode{wire.Mode_BUILDER, wire.Mode_PREPARATION, wire.Mode_RUNTIME} {
		p := &peer{execute: func(*wire.Process, wire.Guest_ExecuteServer) error { return nil }}
		ctx, c := connect(t, mode, p)
		requests := []*wire.Process{process()}
		if mode == wire.Mode_RUNTIME {
			requests[0].Operation = &wire.Operation{Id: "stale"}
			badID, badWindow, noArgs := process(), process(), process()
			badID.ProcessId, badWindow.Terminal, noArgs.Args = "", &rpc.Window{}, nil
			badProcess, badContainer := process(), process()
			badProcess.ProcessId, badContainer.ContainerId = "../invalid", "/other"
			requests = append(requests, badID, badWindow, noArgs, badProcess, badContainer)
		}
		for _, req := range requests {
			if _, err := c.Execute(ctx, req, nil, func(*wire.ExecuteEvent) error { return nil }); err == nil || p.calls.Load() != 0 {
				t.Errorf("sent forbidden %v request", mode)
			}
		}
	}
}

func TestExecuteRejectsUnverifiedEvents(t *testing.T) {
	for _, reason := range []string{"wrong start", "duplicate start", "early output", "early exit", "empty output", "bad status", "done", "stale"} {
		t.Run(reason, func(t *testing.T) {
			p := &peer{execute: func(req *wire.Process, stream wire.Guest_ExecuteServer) error {
				switch reason {
				case "wrong start":
					return stream.Send(started("another-process"))
				case "early output":
					return stream.Send(&wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stdout{Stdout: []byte(secret)}}}})
				case "early exit":
					return stream.Send(final(exited(req.Operation, &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}})))
				}
				if err := stream.Send(started(req.ProcessId)); err != nil {
					return err
				}
				switch reason {
				case "duplicate start":
					return stream.Send(started(req.ProcessId))
				case "empty output":
					return stream.Send(&wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Output{Output: &rpc.Output{}}})
				case "bad status":
					return stream.Send(final(exited(req.Operation, &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 0}})))
				case "done":
					return stream.Send(final(done(req.Operation)))
				default:
					req.Operation.Id = "old"
					return stream.Send(final(exited(req.Operation, &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}})))
				}
			}}
			ctx, c := connect(t, wire.Mode_RUNTIME, p)
			seen := false
			exit, err := c.Execute(ctx, process(), make(chan *rpc.Input), func(e *wire.ExecuteEvent) error {
				if seen || e.GetStarted().GetProcessId() != "process" {
					t.Errorf("forwarded unverified event %v", e)
				}
				seen = true
				return nil
			})
			if !errors.Is(err, state.ErrUnknown) || exit != nil || p.acks.Load() != 0 {
				t.Errorf("accepted %v, err=%v", exit, err)
			}
		})
	}
}

func TestInvalidInputCancelsCommand(t *testing.T) {
	stopped := make(chan struct{})
	p := &peer{execute: func(req *wire.Process, stream wire.Guest_ExecuteServer) error {
		defer close(stopped)
		if err := stream.Send(started(req.ProcessId)); err != nil {
			return err
		}
		if frame, err := stream.Recv(); err == nil {
			t.Errorf("forwarded invalid control: %v", frame)
		}
		return nil
	}}
	ctx, c := connect(t, wire.Mode_RUNTIME, p)
	input := make(chan *rpc.Input, 1)
	input <- &rpc.Input{Data: &rpc.Input_Signal{Signal: 0}}
	_, err := c.Execute(ctx, process(), input, func(*wire.ExecuteEvent) error { return nil })
	if !errors.Is(err, guest.ErrInterrupted) || ctx.Err() != nil {
		t.Errorf("not interrupted: %v", err)
	}
	select {
	case <-stopped:
	case <-ctx.Done():
		t.Fatal("Guest not canceled")
	}
}

func TestStartFailure(t *testing.T) {
	for _, status := range []bool{false, true} {
		p := &peer{execute: func(req *wire.Process, stream wire.Guest_ExecuteServer) error {
			r := &wire.Result{Operation: req.Operation, Outcome: &wire.Result_Failure{Failure: &wire.Failure{Message: secret}}}
			if status {
				r = exited(req.Operation, &rpc.Exit{Status: &rpc.Exit_Failure{Failure: secret}})
			}
			return stream.Send(final(r))
		}, ack: func(_ *wire.Operation, saved *wire.Result) error {
			if saved.GetFailure() == nil {
				t.Error("execution failure not recorded")
			}
			return nil
		}}
		ctx, c := connect(t, wire.Mode_RUNTIME, p)
		exit, err := c.Execute(ctx, process(), nil, func(*wire.ExecuteEvent) error { t.Error("false start"); return nil })
		if exit != nil || err == nil || errors.Is(err, state.ErrUnknown) || strings.Contains(err.Error(), secret) || p.acks.Load() != 1 {
			t.Errorf("start failure reported as %v, %v; ACKs=%d", exit, err, p.acks.Load())
		}
	}
}

func TestExecute(t *testing.T) {
	for _, terminal := range []*rpc.Window{nil, {Rows: 25, Columns: 100}} {
		request := process()
		request.Terminal = terminal
		request.GitConfig = []byte("[user]\nname = " + secret + "\n")
		original := proto.CloneOf(request)
		inputs := []*rpc.Input{
			{Data: &rpc.Input_Stdin{Stdin: []byte(secret)}},
			{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}},
			{Data: &rpc.Input_Signal{Signal: 15}},
		}
		events := []*wire.ExecuteEvent{started(request.ProcessId),
			{Frame: &wire.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stdout{Stdout: []byte(secret)}}}},
		}
		exit := &rpc.Exit{Status: &rpc.Exit_Code{Code: 23}}
		if terminal == nil {
			events = append(events, &wire.ExecuteEvent{Frame: &wire.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stderr{Stderr: []byte("separate")}}}})
		} else {
			inputs = append(inputs, &rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 40, Columns: 120}}})
			exit = &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 15}}
		}
		p := &peer{ack: func(_ *wire.Operation, saved *wire.Result) error {
			if !proto.Equal(saved.GetExit(), exit) {
				t.Errorf("wrong durable status %v", saved)
			}
			return nil
		}}
		p.execute = func(got *wire.Process, stream wire.Guest_ExecuteServer) error {
			op := got.Operation
			got.Operation = nil
			if !proto.Equal(original, got) {
				t.Errorf("process changed: %v", got)
			}
			if err := stream.Send(events[0]); err != nil {
				return err
			}
			for _, want := range inputs {
				frame, err := stream.Recv()
				if err != nil || !proto.Equal(want, frame.GetInput()) {
					t.Errorf("want input %v got %v, %v", want, frame, err)
					return err
				}
			}
			if _, err := stream.Recv(); err != io.EOF {
				t.Errorf("expected half-close: %v", err)
			}
			for _, event := range events[1:] {
				if err := stream.Send(event); err != nil {
					return err
				}
			}
			return stream.Send(final(exited(op, exit)))
		}
		ctx, c := connect(t, wire.Mode_RUNTIME, p)
		input := make(chan *rpc.Input, len(inputs))
		count := 0
		got, err := c.Execute(ctx, request, input, func(event *wire.ExecuteEvent) error {
			if count >= len(events) || !proto.Equal(event, events[count]) {
				t.Errorf("unexpected event %d: %v", count, event)
			}
			if count == 0 {
				for _, frame := range inputs {
					input <- frame
				}
				close(input)
			}
			count++
			return nil
		})
		if err != nil || !proto.Equal(got, exit) || !proto.Equal(request, original) || count != len(events) || p.calls.Load() != 1 || p.acks.Load() != 1 {
			t.Fatalf("result %v, %v; %d events; calls=%d ACKs=%d", got, err, count, p.calls.Load(), p.acks.Load())
		}
	}
}
