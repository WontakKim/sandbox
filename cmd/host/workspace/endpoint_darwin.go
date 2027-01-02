package workspace

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"

	"golang.org/x/sys/unix"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/host"
)

// Management has no lifecycle record. Pin its private directory and unlink
// only the socket we bound, never arbitrary contents at a reused path.
func listenManagement() (net.Listener, func() error, error) {
	dir, err := os.MkdirTemp("/private/tmp", "sbx-management-")
	if err != nil {
		return nil, nil, err
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, nil, err
	}
	parent, err := root.Stat(".")
	if err != nil {
		root.Close()
		return nil, nil, err
	}
	const name = "host.sock"
	listener, err := host.Listen(filepath.Join(dir, name))
	if err != nil {
		root.Close()
		if current, statErr := os.Lstat(dir); statErr == nil && os.SameFile(current, parent) {
			unix.Rmdir(dir)
		}
		return nil, nil, err
	}
	socket, err := root.Lstat(name)
	if err != nil || socket.Mode() != os.ModeSocket|0600 {
		listener.Close()
		root.Close()
		return nil, nil, errors.New("cannot identify management socket")
	}
	return listener, func() error {
		defer root.Close()
		current, err := os.Lstat(dir)
		if err != nil || !os.SameFile(current, parent) || current.Mode() != os.ModeDir|0700 {
			return errors.New("management directory changed")
		}
		info, err := root.Lstat(name)
		if err != nil || !os.SameFile(info, socket) || info.Mode() != socket.Mode() || info.Sys().(*syscall.Stat_t).Nlink != 1 {
			return errors.New("management socket changed")
		}
		if err := root.Remove(name); err != nil {
			return err
		}
		return unix.Rmdir(dir)
	}, nil
}

// gRPC waits for pending HTTP/2 handshakes even on Stop. Include those
// connections in the shutdown deadline, not just established transports.
type drainingListener struct {
	net.Listener
	force context.Context
}

func (l drainingListener) Accept() (net.Conn, error) {
	conn, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	stop := context.AfterFunc(l.force, func() { conn.Close() })
	return &endpointConn{conn, stop}, nil
}

type endpointConn struct {
	net.Conn
	stop func() bool
}

func (c *endpointConn) Close() error {
	c.stop()
	return c.Conn.Close()
}

type endpoint struct {
	host.HostServer
	management bool
	stop       context.CancelFunc
	begin      func() bool
	ready      atomic.Bool
	taken      atomic.Bool
}

var errClaimed = status.Error(codes.FailedPrecondition, "management Host already in use")
var errAbandoned = status.Error(codes.Unavailable, "Host startup expired")

// Opening a stream isn't a launch. Only a delivered request can transfer
// lifetime control from the startup deadline to the application.
type requestStream[Request, Reply any] struct {
	grpc.BidiStreamingServer[Request, Reply]
	begin func(*Request) bool
}

func (s *requestStream[Request, Reply]) Recv() (*Request, error) {
	request, err := s.BidiStreamingServer.Recv()
	if err == nil && s.begin != nil {
		if !s.begin(request) {
			return nil, status.Error(codes.FailedPrecondition, "invalid or expired initial Host request")
		}
		s.begin = nil
	}
	return request, err
}

func (e *endpoint) Change(stream host.Host_ChangeServer) error {
	if !e.ready.Load() {
		return errAbandoned
	}
	if !e.management {
		return e.HostServer.Change(stream)
	}
	if e.taken.Swap(true) {
		return errClaimed
	}
	defer e.stop()
	return e.HostServer.Change(&requestStream[host.ChangeRequest, host.ChangeEvent]{stream, func(r *host.ChangeRequest) bool {
		return r.GetChange() != nil && e.begin()
	}})
}

func (e *endpoint) Execute(stream host.Host_ExecuteServer) error {
	if !e.ready.Load() {
		return errAbandoned
	}
	if e.management {
		return status.Error(codes.FailedPrecondition, "launch requires a workspace Host")
	}
	return e.HostServer.Execute(&requestStream[host.ExecuteRequest, host.ExecuteEvent]{stream, func(r *host.ExecuteRequest) bool {
		return r.GetLaunch() != nil && e.begin()
	}})
}

func (e *endpoint) Inspect(ctx context.Context, request *host.InspectRequest) (*host.InspectReply, error) {
	if !e.ready.Load() {
		return nil, errAbandoned
	}
	if !e.management {
		return e.HostServer.Inspect(ctx, request)
	}
	if e.taken.Swap(true) {
		return nil, errClaimed
	}
	defer e.stop()
	if !e.begin() {
		return nil, errAbandoned
	}
	return e.HostServer.Inspect(ctx, request)
}
