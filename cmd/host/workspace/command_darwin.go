package workspace

import (
	"context"
	"errors"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/config"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

type command struct {
	admission *admission
	authority *authority
	install   installation
	access    *config.Access
	process   *wire.Process
}

// Admission linearizes against revocation here, after all waits for resources.
func (c *command) admit(lost <-chan struct{}, health func() error) error {
	ctx := c.admission.ctx
	release, err := c.authority.fence(ctx)
	if err != nil {
		return err
	}
	defer release()
	if err := c.authority.checkAccess(ctx, c.install, c.access); err != nil {
		return err
	}
	local := c.admission.local
	if err := local.store.Verify(local.owner.Record()); err != nil {
		return err
	}
	if err := health(); err != nil {
		return err
	}
	select {
	case <-lost:
		return errors.New("container access interrupted")
	default:
		return ctx.Err()
	}
}

func (c *command) execute(client *guest.Client, id *wire.Identity, lease *containerLease, health func() error) error {
	a, r, p := c.admission, c.authority.request, c.process
	p.ProcessId, p.ContainerId = a.id, lease.id
	if !fitsCommand(p, id) {
		if err := lease.release(); err != nil {
			return failure(err, "Invalid command and container cleanup not confirmed. Check sbx ls.")
		}
		return status.Error(codes.InvalidArgument, "Check the terminal size and reduce the command or environment size.")
	}
	if err := c.admit(lease.lost, health); err != nil {
		if cleanup := lease.release(); cleanup != nil {
			return failure(errors.Join(err, cleanup), "Access changed and container cleanup was not confirmed. Check sbx ls.")
		}
		return failure(err, "Cannot confirm workspace access. Review project settings and permissions.")
	}
	ctx, cancel := context.WithCancel(a.ctx)
	done := make(chan struct{})
	go func() {
		defer close(done)
		select {
		case <-lease.lost:
			cancel()
		case <-ctx.Done():
		}
	}()
	result := relayCommand(ctx, client, p, r.execute, func() {
		name := r.plan.Image
		if r.plan.WorkspaceImage {
			name = "current"
		}
		a.started(name, p.Args[0], r.launch.Isolated)
	})
	cancel()
	<-done
	var warning string
	select {
	case <-lease.lost:
		warning = "Container access was interrupted. "
	default:
	}
	if result.exit == nil || errors.Is(result.err, state.ErrUnknown) || warning != "" {
		lease.retire()
	}
	if err := lease.release(); err != nil {
		warning += "Container cleanup not confirmed. Check sbx ls."
	}
	if warning != "" && result.sendErr == nil {
		result.sendErr = result.send(a.ctx, &host.ExecuteEvent{Frame: &host.ExecuteEvent_Progress{Progress: "Warning: " + warning}})
	}
	if r.launch.Terminal == nil || len(r.launch.Args) != 0 {
		return result.reply(a.ctx, nil)
	}
	return result.reply(a.ctx, a.countOtherProcesses)
}
