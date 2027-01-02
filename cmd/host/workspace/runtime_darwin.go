package workspace

import (
	"context"
	"errors"
	"sync"
	"time"

	"github.com/opencontainers/go-digest"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

type runtimeBoot struct {
	machine    *vm.Machine
	client     *guest.Client
	containers *containers
	mounts     sync.Map // digest.Digest -> one journaled mount outcome per boot
}

func (b *runtimeBoot) configure(ctx context.Context, local *localWorkspace, m *vm.Machine) error {
	b.machine = m
	if err := local.owner.SetBootID(ctx, m.Identity.BootId); err != nil {
		return err
	}
	client, err := guest.New(local.store, m.Client, m.Identity)
	if err != nil {
		return err
	}
	b.client = client
	if err := client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Configure{Configure: m.Configure}}); err != nil {
		return err
	}
	b.containers = newContainers(local.owner, client, m)
	return nil
}

func watchRuntime(local *localWorkspace, lost <-chan struct{}) {
	<-lost
	local.shutdown()
}

// A failed mutation may already have installed the mount. Never submit it again.
func (b *runtimeBoot) mount(id digest.Digest, install func() error) error {
	outcome, _ := b.mounts.LoadOrStore(id, sync.OnceValue(install))
	return outcome.(func() error)()
}

// The endpoint has drained. Do not discard the recovery record on a failed
// native stop, even if the journal contains a successful Guest shutdown.
func (b *runtimeBoot) finish(owner *state.Owner, closeMachine func() error, detached state.Detached) error {
	var shutdown error
	if b.client != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		shutdown = b.client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Shutdown{Shutdown: &rpc.Empty{}}})
		cancel()
	}
	if closeMachine != nil {
		if err := closeMachine(); err != nil {
			return errors.Join(shutdown, err, owner.Close())
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if err := owner.Finish(ctx, detached); err != nil {
		return errors.Join(shutdown, err, owner.Close())
	}
	return shutdown
}
