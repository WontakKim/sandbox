package workspace

import (
	"context"
	"errors"
	"fmt"
	"io"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

type relayResult struct {
	exit       *rpc.Exit
	err        error
	hasStarted bool
	sendErr    error
	send       func(context.Context, *host.ExecuteEvent) error
}

// relayCommand and its result own the approved stream through the final reply.
// Pass a child of the admission context as ctx. The caller may cancel that child
// when relayCommand returns, so use the admission context for result.reply.
// onStarted runs before the CLI can observe the start. Only exit and errors.Is
// on err are for lifecycle decisions; err may contain private storage details.
func relayCommand(ctx context.Context, client *guest.Client, process *wire.Process, stream host.Host_ExecuteServer, onStarted func()) relayResult {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	result := relayResult{send: newRelaySender(stream)}
	input := make(chan *rpc.Input)
	result.exit, result.err = client.Execute(ctx, process, input, func(event *wire.ExecuteEvent) error {
		frame := &host.ExecuteEvent{}
		if started := event.GetStarted(); started != nil {
			result.hasStarted = true
			onStarted()
			frame.Frame = &host.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: started.ProcessId}}
		} else {
			frame.Frame = &host.ExecuteEvent_Output{Output: &rpc.Output{Data: event.GetOutput().Data}}
		}
		result.sendErr = result.send(ctx, frame)
		if result.sendErr == nil && event.GetStarted() != nil {
			go relayInput(ctx, cancel, stream, input, process.Terminal != nil)
		}
		return result.sendErr
	})
	if context.Cause(ctx) == errCommandInput {
		result.err = errors.Join(result.err, errCommandInput)
	}
	return result
}

var errCommandInput = errors.New("invalid command input")

// A blocked Recv is released by gRPC when the handler returns, not by canceling ctx.
func relayInput(ctx context.Context, cancel context.CancelCauseFunc, stream host.Host_ExecuteServer, input chan<- *rpc.Input, hasTerminal bool) {
	eof := false
	for ctx.Err() == nil {
		frame, err := stream.Recv()
		if err == io.EOF {
			close(input)
			return
		}
		if err != nil {
			cancel(err)
			return
		}
		if !isValidRelayInput(frame, hasTerminal, eof) {
			cancel(errCommandInput)
			return
		}
		value := frame.GetInput()
		eof = eof || value.GetEof() != nil
		select {
		case input <- value:
		case <-ctx.Done():
			return
		}
	}
}

func isValidRelayInput(frame *host.ExecuteRequest, hasTerminal, eof bool) bool {
	value := frame.GetInput()
	if !value.IsValid() || len(frame.ProtoReflect().GetUnknown()) != 0 || len(value.ProtoReflect().GetUnknown()) != 0 {
		return false
	}
	switch data := value.Data.(type) {
	case *rpc.Input_Resize:
		return hasTerminal && len(data.Resize.ProtoReflect().GetUnknown()) == 0
	case *rpc.Input_Eof:
		return !eof && len(data.Eof.ProtoReflect().GetUnknown()) == 0
	case *rpc.Input_Stdin:
		return !eof
	default:
		return true
	}
}

// Keep a single Send in flight, including the final reply. Flow control can
// block it until the handler returns, so the sender must never wait for a reader.
func newRelaySender(stream host.Host_ExecuteServer) func(context.Context, *host.ExecuteEvent) error {
	frames := make(chan *host.ExecuteEvent)
	sent := make(chan error, 1)
	closed := stream.Context().Done()
	go func() {
		for {
			select {
			case event := <-frames:
				sent <- stream.Send(event)
			case <-closed:
				return
			}
		}
	}()
	return func(ctx context.Context, event *host.ExecuteEvent) error {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case frames <- event:
		}
		select {
		case err := <-sent:
			if err == nil {
				return nil
			}
		case <-ctx.Done():
		}
		return status.Error(codes.Unavailable, "command stream interrupted")
	}
}

func (r relayResult) reply(ctx context.Context, countOtherProcesses func() uint32) error {
	if r.sendErr != nil {
		return r.sendErr
	}
	if r.exit != nil && r.err != nil {
		var warnings []string
		if errors.Is(r.err, errCommandInput) {
			warnings = append(warnings, "Invalid command input.")
		}
		if errors.Is(r.err, guest.ErrInterrupted) {
			warnings = append(warnings, "Command output may be incomplete.")
		}
		if errors.Is(r.err, guest.ErrAck) {
			warnings = append(warnings, "The command result was saved, but its acknowledgement was not confirmed.")
		}
		if len(warnings) == 0 {
			warnings = append(warnings, "Could not confirm that the command result was saved.")
		}
		message := "Warning: " + strings.Join(warnings, " ")
		if err := r.send(ctx, &host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: message}}); err != nil {
			return err
		}
	}
	exit := r.cliExit()
	event := &host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: exit}}
	if exit.GetFailure() == "" && countOtherProcesses != nil {
		event.OtherProcessCount = countOtherProcesses()
	}
	return r.send(ctx, event)
}

func (r relayResult) cliExit() *rpc.Exit {
	if r.hasStarted && r.exit != nil {
		return r.exit
	}
	message := "could not complete command execution"
	switch {
	case r.exit != nil:
		// A query can recover status but not Started. The CLI requires Started for numeric exits.
		message = fmt.Sprintf("start notification lost; command exited with code %d", r.exit.GetCode())
		if signal := r.exit.GetSignal(); signal != 0 {
			message = fmt.Sprintf("start notification lost; command ended on signal %d", signal)
		}
	case errors.Is(r.err, state.ErrUnknown):
		message = "command result not confirmed; check sbx ps before trying again"
	}
	if errors.Is(r.err, errCommandInput) {
		message = errCommandInput.Error() + "; " + message
	}
	return &rpc.Exit{Status: &rpc.Exit_Failure{Failure: message}}
}
