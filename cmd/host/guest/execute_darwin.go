package guest

import (
	"context"
	"errors"
	"io"
	"sync"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

var ErrInterrupted = errors.New("Guest command stream interrupted; output may be incomplete")

// Execute emits Started and Output serially; emit must return on cancellation.
// A nil or closed input ends all input. Send an explicit EOF to keep controls
// available. A non-nil exit is confirmed even if delivery or the ACK failed.
func (c *Client) Execute(ctx context.Context, request *wire.Process, input <-chan *rpc.Input, emit func(*wire.ExecuteEvent) error) (*rpc.Exit, error) {
	if c.identity.Mode != wire.Mode_RUNTIME || request == nil || request.Operation != nil || emit == nil ||
		!guestID.MatchString(request.ProcessId) || !guestID.MatchString(request.ContainerId) ||
		len(request.Args) == 0 || request.Args[0] == "" || request.Terminal != nil && !request.Terminal.IsValid() {
		return nil, errors.New("invalid process request for this Guest")
	}
	op, err := c.begin(ctx)
	if err != nil {
		return nil, err
	}
	p := proto.CloneOf(request)
	p.Operation = op
	result, streamErr := c.stream(ctx, p, input, emit)
	if streamErr == state.ErrUnknown {
		return nil, streamErr
	}
	exit, err := c.finish(ctx, op, result, true)
	return exit, errors.Join(ctx.Err(), streamErr, err)
}

func (c *Client) stream(parent context.Context, p *wire.Process, input <-chan *rpc.Input, emit func(*wire.ExecuteEvent) error) (*wire.Result, error) {
	ctx, cancel := context.WithCancel(parent)
	var sender sync.WaitGroup
	defer func() {
		cancel()
		sender.Wait()
	}()
	stream, err := c.peer.Execute(ctx)
	if err != nil {
		return nil, ErrInterrupted
	}
	if err := stream.Send(&wire.ExecuteRequest{Frame: &wire.ExecuteRequest_Process{Process: p}}); err != nil {
		return nil, ErrInterrupted
	}
	hasStarted := false
	for {
		event, err := stream.Recv()
		if err != nil {
			return nil, ErrInterrupted
		}
		if result := event.GetResult(); result != nil {
			if result.GetPending() != nil {
				return result, ErrInterrupted
			}
			if !hasStarted && result.GetExit() != nil && result.GetExit().GetFailure() == "" {
				return nil, state.ErrUnknown
			}
			return result, nil
		}
		if hasStarted {
			if event.GetOutput().GetData() == nil {
				return nil, state.ErrUnknown
			}
		} else if event.GetStarted().GetProcessId() != p.ProcessId {
			return nil, state.ErrUnknown
		}
		if err := emit(event); err != nil {
			return nil, ErrInterrupted
		}
		if !hasStarted {
			hasStarted = true
			sender.Go(func() {
				if err := sendInput(ctx, stream, input); err != nil && err != io.EOF {
					cancel()
				}
			})
		}
	}
}

func sendInput(ctx context.Context, stream wire.Guest_ExecuteClient, input <-chan *rpc.Input) error {
	for input != nil {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case frame, ok := <-input:
			if !ok {
				return stream.CloseSend()
			}
			if !frame.IsValid() {
				return errors.New("invalid terminal input")
			}
			if err := stream.Send(&wire.ExecuteRequest{Frame: &wire.ExecuteRequest_Input{Input: frame}}); err != nil {
				return err
			}
		}
	}
	return stream.CloseSend()
}
