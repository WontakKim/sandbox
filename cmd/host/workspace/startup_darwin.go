package workspace

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"net"
	"os"
	"path/filepath"
	"sync"
	"time"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto"
	"sbx/proto/host"
)

// Startup uses the physical Home passed to state.Open. An empty Workspace
// selects the one-shot management role.
type Startup struct {
	Peers     Peers
	Home      string
	Workspace string
	Pipe      *os.File

	// Handler binds the elected owner (nil for management) without starting
	// work. Execute must count every successful initial Recv at the launch
	// gate, including requests that subsequently fail validation.
	Handler func(*state.Owner) host.HostServer
}

type startupReply struct {
	Socket   string         `json:"socket,omitempty"`
	Identity *host.Identity `json:"identity,omitempty"`
	Error    string         `json:"error,omitempty"`
}

// The CLI reads one bounded line through EOF. Never block election on an
// invalid or undrained inherited descriptor.
func (s Startup) reply(frame startupReply, commit func()) error {
	defer s.Pipe.Close()
	data, err := json.Marshal(frame)
	if err != nil || len(data) >= 16<<10 {
		return errors.New("invalid Host startup frame")
	}
	fd := int(s.Pipe.Fd())
	if err := unix.SetNonblock(fd, true); err != nil {
		return err
	}
	data = append(data, '\n')
	if n, err := unix.Write(fd, data); err != nil || n != len(data) {
		return errors.New("cannot report Host readiness to sbx")
	}
	if commit != nil {
		commit()
	}
	return nil
}

func (s Startup) failure(message string) (*state.Owner, error) {
	return nil, errors.Join(errors.New(message), s.reply(startupReply{Error: message}, nil))
}

// Serve closes the startup pipe and drains the endpoint before returning.
// Cancel ctx when the launch gate requests shutdown. Handlers must respect
// RPC cancellation. Only a non-nil returned owner needs teardown and Finish.
func (s Startup) Serve(ctx context.Context) (*state.Owner, error) {
	startup, cancel := context.WithTimeout(ctx, 25*time.Second)
	defer cancel()
	return s.serve(ctx, startup)
}

func (s Startup) serve(ctx, startup context.Context) (owner *state.Owner, err error) {
	fd := s.Pipe.Fd()
	flags, err := unix.FcntlInt(fd, unix.F_GETFL, 0)
	var info unix.Stat_t
	if err != nil || flags&unix.O_ACCMODE != unix.O_WRONLY || unix.Fstat(int(fd), &info) != nil ||
		info.Mode&unix.S_IFMT != unix.S_IFIFO || info.Nlink != 0 {
		return nil, errors.New("start sbx-host through sbx")
	}
	unix.CloseOnExec(int(fd))
	if s.Peers.Store == nil || s.Handler == nil || !filepath.IsAbs(s.Home) {
		return s.failure("cannot open Host state; check HOME and ~/.sbx permissions")
	}
	if s.Workspace == "" {
		listener, remove, listenErr := listenManagement()
		if listenErr != nil {
			return s.failure("cannot listen on the private Host socket; check /private/tmp permissions")
		}
		defer func() { err = errors.Join(err, remove()) }()
		return s.run(ctx, startup, nil, listener, nil)
	}
	if !filepath.IsAbs(s.Workspace) {
		return s.failure("choose an absolute project directory")
	}
	w, err := s.Peers.Store.Resolve(s.Workspace)
	if err != nil {
		return s.failure("cannot open the workspace; check the project path and permissions")
	}
	// Listen publishes a record before the first CLI receives its reply. Do
	// not route competing launches to a Host that may still roll back.
	guard, err := storage.Acquire(startup, filepath.Join(s.Home, ".sbx/state/locks", "startup-"+w.ID+".lock"))
	if err != nil {
		return s.failure("cannot coordinate workspace startup; check sbx ls")
	}
	defer func() {
		if owner == nil {
			err = errors.Join(err, guard.Close())
		}
	}()
	rows, err := s.Peers.Store.Records(startup)
	if err != nil {
		return s.failure("cannot verify workspace state; check sbx ls")
	}
	for _, r := range rows {
		if r.Workspace != w {
			continue
		}
		identity, err := s.verifyWorkspace(startup, r, guard)
		if err == nil {
			return nil, s.reply(startupReply{Socket: r.Socket, Identity: identity}, nil)
		}
		if guard.Check() != nil || s.Peers.recover(startup, r) != nil {
			return s.failure("cannot verify the workspace Host; check sbx ls")
		}
		break
	}
	elected, err := s.Peers.Store.Start(startup, w)
	if err != nil {
		return s.failure("cannot start the workspace; check sbx ls")
	}
	defer func() {
		if owner == nil {
			err = errors.Join(err, guard.Check())
			cleanup, cancel := context.WithTimeout(context.Background(), peerTimeout)
			defer cancel()
			if failure := elected.Finish(cleanup, s.Peers.Detached); failure != nil {
				err = errors.Join(err, failure, elected.Close())
			}
		}
	}()
	listener, err := elected.Listen(startup, host.Listen)
	if err != nil {
		return s.failure("cannot create the workspace Host socket")
	}
	return s.run(ctx, startup, elected, listener, guard)
}

func (s Startup) verifyWorkspace(ctx context.Context, r state.Record, guard *storage.Lock) (*host.Identity, error) {
	conn, identity, err := s.Peers.Connect(ctx, r)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	current, err := s.Peers.Store.Resolve(s.Workspace)
	if err != nil || current != r.Workspace || s.Peers.Store.Verify(r) != nil || guard.Check() != nil || ctx.Err() != nil {
		return nil, state.ErrRecovery
	}
	return identity, nil
}

func (s Startup) run(ctx, startup context.Context, owner *state.Owner, listener net.Listener, guard *storage.Lock) (*state.Owner, error) {
	ctx, stop := context.WithCancel(ctx)
	defer stop()
	disarm := context.AfterFunc(startup, stop)
	defer disarm()
	identity := &host.Identity{Version: rpc.Version, RunId: rand.Text(), Pid: int64(os.Getpid())}
	if owner != nil {
		r := owner.Record()
		identity.WorkspaceId, identity.RunId = r.Workspace.ID, r.RunID
	}
	handler := &endpoint{HostServer: s.Handler(owner), management: owner == nil, stop: stop, begin: sync.OnceValue(disarm)}
	if handler.HostServer == nil {
		listener.Close()
		return s.failure("cannot initialize the Host service")
	}
	server, err := host.NewServer(identity.WorkspaceId, identity.RunId, handler)
	if err != nil {
		listener.Close()
		return s.failure("cannot initialize the Host service")
	}
	finished := make(chan error, 1)
	force, closePeers := context.WithCancel(context.Background())
	defer closePeers()
	go func() { finished <- server.Serve(drainingListener{listener, force}) }()
	defer func() {
		deadline := time.AfterFunc(2*time.Second, closePeers)
		server.GracefulStop()
		deadline.Stop()
	}()
	path := listener.Addr().String()
	if owner == nil {
		probe, cancel := context.WithTimeout(startup, peerTimeout)
		conn, err := host.Connect(probe, path, identity)
		cancel()
		if err != nil {
			return s.failure("cannot verify the private Host endpoint")
		}
		conn.Close()
	} else {
		identity, err = s.verifyWorkspace(startup, owner.Record(), guard)
		if err != nil {
			return s.failure("cannot verify the workspace Host endpoint")
		}
	}
	if err := s.reply(startupReply{Socket: path, Identity: identity}, func() {
		handler.ready.Store(true)
		if guard != nil {
			guard.Close()
		}
	}); err != nil {
		return nil, err
	}
	select {
	case err := <-finished:
		return owner, err
	case <-ctx.Done():
		return owner, nil
	}
}
