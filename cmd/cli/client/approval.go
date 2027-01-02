package client

import (
	"context"
	"errors"
	"io"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

// ErrUserCanceled distinguishes a declined prompt from a canceled RPC.
var ErrUserCanceled = errors.New("user canceled")

// Keep one Recv in flight while the CLI waits for approval. If the Host
// withdraws the request, the wait ends without requiring user input.
// Cancellation can still race with a terminal read.
func receive[T interface{ GetPrompt() *host.Prompt }](ctx context.Context, recv func() (T, error), send func(*host.Decision) error, canRestrict bool, beforePrompt func()) (T, error) {
	event, err := recv()
	for err == nil && event.GetPrompt() != nil {
		beforePrompt()
		prompt := event.GetPrompt()
		waiting, stop := context.WithCancel(ctx)
		done := make(chan struct{})
		go func() {
			event, err = recv()
			stop()
			close(done)
		}()
		decision, promptErr := terminal.Decide(waiting, prompt, canRestrict)
		stop()
		var zero T
		if promptErr == nil {
			if sendErr := send(decision); sendErr != nil && sendErr != io.EOF {
				return zero, sendErr
			}
		} else if !errors.Is(promptErr, context.Canceled) {
			return zero, promptErr
		}
		<-done
		if decision.GetChoice() == host.Decision_CANCEL {
			return zero, ErrUserCanceled
		}
		if promptErr != nil && err == nil {
			return zero, errors.New("approval withdrawn by sbx-host")
		}
	}
	return event, err
}
