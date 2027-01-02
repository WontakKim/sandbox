package client

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

type buildProgress struct {
	terminal.Progress
	last *host.BuildProgress
}

func (progress *buildProgress) updateBuild(p *host.BuildProgress, explicit bool) bool {
	if p == nil || time.Duration(p.ElapsedNanos) < progress.Elapsed() {
		return false
	}
	if p.CompletedVertices != 0 && p.Phase != host.BuildProgress_SOLVE {
		return false
	}
	progress.last = p
	elapsed := time.Duration(p.ElapsedNanos)
	var label string
	switch p.Phase {
	case host.BuildProgress_CHECK:
		label = "Checking image"
	case host.BuildProgress_QUEUE:
		label = "Waiting for builder"
	case host.BuildProgress_INPUTS:
		label = "Preparing inputs"
	case host.BuildProgress_SOLVE:
		label = "Building image"
	case host.BuildProgress_VERIFY:
		label = "Verifying build stage"
	case host.BuildProgress_PUBLISH:
		label = "Publishing image"
	case host.BuildProgress_REUSED:
		if p.Parent {
			progress.Note("Reused parent image", elapsed)
			return true
		}
		if explicit {
			return false
		}
		progress.End(elapsed)
		progress.Finish("Reused image", true)
		return true
	case host.BuildProgress_BUILT:
		progress.End(elapsed)
		if !explicit && !p.Parent {
			progress.Finish("Built image", true)
		}
		return true
	default:
		return false
	}
	if p.Parent {
		label = "Parent: " + label
	}
	if n := p.CompletedVertices; n != 0 {
		if n == 1 {
			return progress.Detail(label, "1 step done", elapsed)
		}
		return progress.Detail(label, fmt.Sprintf("%d steps done", n), elapsed)
	}
	progress.Step(label, elapsed)
	return true
}

func (progress *buildProgress) interruptBuild(ctx context.Context, err error) {
	if ctx.Err() != nil || err == ErrUserCanceled || status.Code(err) == codes.Canceled {
		progress.Cancel("Build canceled")
		return
	}
	title := "Build not confirmed"
	if last := progress.last; last != nil && status.Code(err) == codes.FailedPrecondition {
		switch {
		case last.Phase == host.BuildProgress_BUILT && !last.Parent:
			title = "Build command error"
		case last.Phase != host.BuildProgress_PUBLISH:
			title = "Build failed"
		}
	}
	progress.Finish(title, false)
}

func Change(ctx context.Context, peer host.HostClient, change *host.Change) (result error) {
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
	var progress buildProgress
	progress.Out = os.Stderr
	defer func() { progress.interruptBuild(ctx, result) }()
	for {
		event, err := receive(ctx, stream.Recv, reply, false, progress.Pause)
		if isUnconfirmed(err) {
			return errors.New("change not confirmed; check its status before trying again")
		}
		if err != nil {
			return err
		}
		switch frame := event.Frame.(type) {
		case *host.ChangeEvent_BuildProgress:
			if change.GetBuild() == nil || !progress.updateBuild(frame.BuildProgress, true) {
				return errors.New("invalid build reply from sbx-host")
			}
		case *host.ChangeEvent_Progress:
			progress.Notice(frame.Progress)
		case *host.ChangeEvent_Completed:
			if change.GetBuild() != nil {
				progress.Finish(terminal.Text(frame.Completed), true)
			} else if frame.Completed != "" {
				fmt.Fprintln(os.Stderr, terminal.Text(frame.Completed))
			}
			return nil
		default:
			return errors.New("invalid change reply from sbx-host")
		}
	}
}
