package workspace

import (
	"context"
	"time"

	"google.golang.org/grpc"

	"sbx/cmd/host/state"
	"sbx/proto"
	"sbx/proto/host"
)

const peerTimeout = 3 * time.Second

type Peers struct {
	Store    *state.Store
	Detached state.Detached
}

func (p Peers) recover(ctx context.Context, r state.Record) error {
	ctx, cancel := context.WithTimeout(ctx, peerTimeout)
	defer cancel()
	return p.Store.Recover(ctx, r, p.Detached)
}

// Connect authenticates one run. The caller owns the returned connection and
// can pass the verified identity and record's socket to the launching CLI.
func (p Peers) Connect(ctx context.Context, r state.Record) (*grpc.ClientConn, *host.Identity, error) {
	if err := p.Store.Verify(r); err != nil {
		return nil, nil, err
	}
	identity := &host.Identity{
		Version: rpc.Version, WorkspaceId: r.Workspace.ID, RunId: r.RunID, Pid: int64(r.Host.PID),
	}
	ctx, cancel := context.WithTimeout(ctx, peerTimeout)
	defer cancel()
	conn, err := host.Connect(ctx, r.Socket, identity)
	if err != nil {
		return nil, nil, err
	}
	return conn, identity, nil
}
