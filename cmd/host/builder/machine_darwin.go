package builder

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"time"

	"github.com/moby/buildkit/client"
	"github.com/moby/buildkit/worker/label"
	"github.com/opencontainers/go-digest"
	"golang.org/x/sys/unix"
	"google.golang.org/grpc"

	"sbx/cmd/host/guest"
	"sbx/cmd/host/image"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
)

// Worker diagnostics can include commands, paths and arbitrary build output.
var ErrSolve = errors.New("image build failed; check the Containerfile and access to its dependencies")

// Resolve transfers a verified image pin to the caller. Only explicit global
// builds consume edits to global recipes. Close the pin after use.
func (b Builder) Resolve(ctx context.Context, r Request) (*image.Pin, error) {
	return b.resolve(ctx, r, b.run)
}

func (b Builder) run(ctx context.Context, q *queue, s stage, in *image.Inputs, recheck func(context.Context) error) (id digest.Digest, err error) {
	if err := q.verify(s); err != nil {
		return "", err
	}
	m, err := vm.Start(ctx, vm.Config{SystemDir: b.SystemDir, Mode: wire.Mode_BUILDER, RunID: s.RunID, Disk: s.Disk, Kind: wire.Disk_NEW})
	if err != nil {
		return "", err
	}
	defer func() {
		if stopErr := m.Close(); stopErr != nil {
			err = errors.Join(err, errRecovery, stopErr)
		}
		err = errors.Join(err, m.Err())
	}()
	peer, err := guest.New(q.state, m.Client, m.Identity)
	if err != nil {
		return "", err
	}
	if err := s.recordBoot(m.Identity.BootId); err != nil {
		return "", err
	}
	defer func() {
		shutdown, cancel := context.WithTimeout(context.WithoutCancel(ctx), 20*time.Second)
		defer cancel()
		err = errors.Join(err, peer.Apply(shutdown, &wire.Mutation{Action: &wire.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}))
	}()
	startup, stop := context.WithTimeout(ctx, 45*time.Second)
	defer stop()
	if err := peer.Apply(startup, &wire.Mutation{Action: &wire.Mutation_Configure{Configure: m.Configure}}); err != nil {
		return "", err
	}
	work, cancel := context.WithCancel(ctx)
	defer cancel()
	go func() {
		select {
		case <-m.Done():
			cancel()
		case <-work.Done():
		}
	}()
	return solve(work, m, in, func(ctx context.Context) error {
		if err := recheck(ctx); err != nil {
			return err
		}
		return q.lock.Check()
	})
}

func (s stage) recordBoot(id string) error {
	f, err := os.OpenFile(filepath.Join(s.data(), "boot"), os.O_WRONLY|os.O_CREATE|os.O_EXCL|unix.O_NOFOLLOW_ANY, 0600)
	if err != nil {
		return err
	}
	_, err = f.WriteString(id)
	return errors.Join(err, f.Sync(), f.Close())
}

func solve(ctx context.Context, m *vm.Machine, in *image.Inputs, recheck func(context.Context) error) (id digest.Digest, err error) {
	opt, err := solveOptions(in)
	if err != nil {
		return "", err
	}
	defer func() { err = errors.Join(err, opt.Close()) }()
	var dialed atomic.Bool
	c, err := client.New(ctx, "passthrough:///builder", client.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
		if dialed.Swap(true) {
			return nil, net.ErrClosed
		}
		return m.DialBuildKit(ctx)
	}), client.WithGRPCDialOption(grpc.WithDisableRetry()))
	if err != nil {
		return "", err
	}
	defer func() { err = errors.Join(err, c.Close()) }()
	ready, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	workers, err := c.ListWorkers(ready)
	if err != nil || len(workers) != 1 || workers[0].Labels[label.Executor] != "oci" || workers[0].Labels[label.Snapshotter] != "overlayfs" {
		return "", errors.New("could not confirm the OCI build worker")
	}
	if err := recheck(ctx); err != nil {
		return "", err
	}
	result, err := c.Solve(ctx, nil, opt.SolveOpt, nil)
	if err != nil {
		return "", errors.Join(ErrSolve, ctx.Err())
	}
	return digest.Digest(result.ExporterResponse["containerimage.digest"]), nil
}
