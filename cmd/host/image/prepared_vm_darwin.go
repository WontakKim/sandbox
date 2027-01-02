package image

import (
	"context"
	"errors"
	"fmt"
	"time"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

var ErrUnpack = errors.New("Guest could not apply or verify the image layers")
var errStop = errors.New("preparation VM stop not confirmed; preserve the disk for recovery")

// Prepare borrows a live, approved pin. For project approvals, fence rechecks
// authority and returns a release function for the final publication only.
func (s *Store) Prepare(ctx context.Context, pin *Pin, journal *state.Store, systemDir string, fence func() (func(), error)) (*Prepared, error) {
	return s.prepare(ctx, pin, journal, fence, func(ctx context.Context, cfg vm.Config, req *wire.Prepare) error {
		cfg.SystemDir = systemDir
		return runPreparation(ctx, journal, cfg, req)
	})
}

func runPreparation(ctx context.Context, journal *state.Store, cfg vm.Config, req *wire.Prepare) (err error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	machine, err := vm.Start(ctx, cfg)
	if err != nil {
		return err
	}
	defer func() {
		if stop := machine.Close(); stop != nil {
			err = errors.Join(err, errStop, stop)
		}
	}()
	client, err := guest.New(journal, machine.Client, machine.Identity)
	if err != nil {
		return err
	}
	if err = client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Configure{Configure: machine.Configure}}); err != nil {
		return fmt.Errorf("configure preparation disk: %w", err)
	}
	err = client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Prepare{Prepare: req}})
	if err != nil && !onlyNoSpace(err) {
		return errors.Join(ErrUnpack, err)
	}
	if shutdown := client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}); shutdown != nil {
		return errors.Join(err, fmt.Errorf("shut down preparation: %w", shutdown))
	}
	return errors.Join(err, machine.Err())
}

// Mount supplies one new digest to the owning Workspace. Call it once per
// digest and boot, while holding Prepared and before starting a container.
func (p *Prepared) Mount(ctx context.Context, owner *state.Owner, client *guest.Client) error {
	if owner == nil || client == nil {
		return errors.New("a workspace and its verified Guest are required")
	}
	id, err := p.lock.Identity()
	if err != nil {
		return err
	}
	r, err := verifyRoot(p.dir, p.root.Reference, id)
	if err != nil || r != p.root {
		return errors.Join(errCache, err)
	}
	source := r.disk(p.dir)
	disk, err := owner.CloneImage(ctx, source, r.Manifest.Encoded())
	if err != nil {
		return err
	}
	if !disk.ReadOnly || disk.ID == source.ID {
		return errCache
	}
	if err := errors.Join(r.verifyDisk(disk), source.Check(), p.lock.Check()); err != nil {
		return err
	}
	m := &wire.MountImage{Tag: vm.ImagesTag, ManifestDigest: string(r.Manifest)}
	if err := client.Apply(ctx, &wire.Mutation{Action: &wire.Mutation_MountImage{MountImage: m}}); err != nil {
		return err
	}
	p.recordUse()
	return nil
}
