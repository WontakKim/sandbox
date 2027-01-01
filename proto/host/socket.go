package host

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"sync/atomic"
	"syscall"

	"google.golang.org/grpc"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
)

func checkPrivate(path string, kind os.FileMode) error {
	if !filepath.IsAbs(path) {
		return errors.New("Host socket requires an absolute path")
	}
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if info.Mode().Type() != kind || info.Mode().Perm()&0077 != 0 || info.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) {
		return fmt.Errorf("expected a private, user-owned %s at %s", kind, path)
	}
	return nil
}

func checkPeer(conn *net.UnixConn, expectedPID int64) error {
	raw, err := conn.SyscallConn()
	if err != nil {
		return err
	}
	var uid uint32
	var pid int64
	if controlErr := raw.Control(func(fd uintptr) {
		uid, pid, err = peerCredentials(int(fd))
	}); controlErr != nil {
		return controlErr
	}
	if err != nil {
		return err
	}
	if uid != uint32(os.Geteuid()) || pid <= 0 || (expectedPID != 0 && pid != expectedPID) {
		return errors.New("unexpected Host socket peer")
	}
	return nil
}

type privateListener struct{ *net.UnixListener }

func (l privateListener) Accept() (net.Conn, error) {
	conn, err := l.AcceptUnix()
	if err != nil {
		return nil, err
	}
	if err := checkPeer(conn, 0); err != nil {
		conn.Close()
		return nil, err
	}
	return conn, nil
}

// Listen requires a private runtime directory. Its lifecycle owner, not Close,
// removes the socket after verifying ownership under the lifecycle lock.
func Listen(path string) (net.Listener, error) {
	if err := checkPrivate(filepath.Dir(path), os.ModeDir); err != nil {
		return nil, err
	}
	listener, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		return nil, err
	}
	listener.SetUnlinkOnClose(false)
	if err := os.Chmod(path, 0600); err != nil {
		listener.Close()
		return nil, err
	}
	return privateListener{listener}, nil
}

// Connect binds a connection to one independently identified Host. A lost
// connection requires a fresh ownership check, not a transparent reconnect.
func Connect(ctx context.Context, path string, expected *Identity) (*grpc.ClientConn, error) {
	if expected.GetVersion() != rpc.Version || expected.GetPid() <= 0 || expected.GetRunId() == "" {
		return nil, errors.New("missing or incompatible Host identity")
	}
	if err := checkPrivate(filepath.Dir(path), os.ModeDir); err != nil {
		return nil, err
	}
	if err := checkPrivate(path, os.ModeSocket); err != nil {
		return nil, err
	}
	var used atomic.Bool
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) {
		if used.Swap(true) {
			return nil, errors.New("Host connection lost; verify ownership before reconnecting")
		}
		socket, err := (&net.Dialer{}).DialContext(ctx, "unix", path)
		if err != nil {
			return nil, err
		}
		if err := checkPeer(socket.(*net.UnixConn), expected.Pid); err != nil {
			socket.Close()
			return nil, err
		}
		return socket, nil
	})
	if err != nil {
		return nil, err
	}
	actual, err := NewHostClient(conn).Handshake(ctx, &rpc.Hello{Version: rpc.Version})
	if err != nil {
		conn.Close()
		return nil, err
	}
	if !proto.Equal(actual, expected) {
		conn.Close()
		return nil, errors.New("Host identity changed; verify Workspace ownership")
	}
	return conn, nil
}
