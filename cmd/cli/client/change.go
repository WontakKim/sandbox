package client

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

func Change(ctx context.Context, peer host.HostClient, change *host.Change) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	stream, err := peer.Change(ctx)
	if err != nil {
		return err
	}
	err = stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}})
	if err != nil && err != io.EOF {
		return err
	}
	reply := func(d *host.Decision) error {
		return stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: d}})
	}
	for {
		event, err := receive(ctx, stream.Recv, reply, false)
		if isUnconfirmed(err) {
			return errors.New("change not confirmed; check its status before trying again")
		}
		if err != nil {
			return err
		}
		switch frame := event.Frame.(type) {
		case *host.ChangeEvent_Progress:
			fmt.Fprintln(os.Stderr, terminal.Text(frame.Progress))
		case *host.ChangeEvent_Completed:
			if frame.Completed != "" {
				fmt.Fprintln(os.Stderr, terminal.Text(frame.Completed))
			}
			return nil
		default:
			return errors.New("invalid change reply from sbx-host")
		}
	}
}
