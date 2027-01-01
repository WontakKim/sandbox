package client

import (
	"context"
	"errors"
	"io"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

// The Host can abort a pending approval (for example, if the project changed).
// Keep one Recv in flight while reading the terminal so a stale prompt cannot
// capture input after the request is gone.
func receive[T interface{ GetPrompt() *host.Prompt }](ctx context.Context, recv func() (T, error), send func(*host.Decision) error, canRestrict bool) (T, error) {
	event, err := recv()
	for err == nil && event.GetPrompt() != nil {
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
			return zero, errors.New("cancelled")
		}
		if promptErr != nil && err == nil {
			return zero, errors.New("approval withdrawn by sbx-host")
		}
	}
	return event, err
}
