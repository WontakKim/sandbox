package host_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"sbx/proto"
	"sbx/proto/host"
)

type impersonatingHost struct {
	host.UnimplementedHostServer
	claim *host.Identity
}

func (h impersonatingHost) Handshake(context.Context, *rpc.Hello) (*host.Identity, error) {
	return h.claim, nil
}

func TestUnixPeerIdentity(t *testing.T) {
	dir, err := os.MkdirTemp("", "rpc")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "host.sock")
	listener, err := host.Listen(path)
	if err != nil {
		t.Fatal(err)
	}
	// Matching claims alone must not satisfy OS peer verification.
	claim := &host.Identity{Version: rpc.Version, WorkspaceId: "project", RunId: "run", Pid: int64(os.Getpid()) + 1}
	server := rpc.NewServer()
	host.RegisterHostServer(server, impersonatingHost{claim: claim})
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	if conn, err := host.Connect(ctx, path, claim); err == nil {
		conn.Close()
		t.Fatal("trusted a PID not corroborated by the kernel")
	}
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
}

func TestUnixSocket(t *testing.T) {
	// Keep the socket path within Darwin's sockaddr_un limit.
	dir, err := os.MkdirTemp("", "rpc")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	path := filepath.Join(dir, "host.sock")
	if err := os.Chmod(dir, 0755); err != nil {
		t.Fatal(err)
	}
	if l, err := host.Listen(path); err == nil {
		l.Close()
		t.Fatal("listened in a public directory")
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	listener, err := host.Listen(path)
	if err != nil {
		t.Fatal(err)
	}
	server, err := host.NewServer("project", "run", host.UnimplementedHostServer{})
	if err != nil {
		t.Fatal(err)
	}
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	pid := int64(os.Getpid())
	expected := &host.Identity{Version: rpc.Version, WorkspaceId: "project", RunId: "run", Pid: pid}
	conn, err := host.Connect(ctx, path, expected)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close()
	for _, stale := range []*host.Identity{
		{Version: rpc.Version + 1, WorkspaceId: "project", RunId: "run", Pid: pid},
		{Version: rpc.Version, WorkspaceId: "other", RunId: "run", Pid: pid},
		{Version: rpc.Version, WorkspaceId: "project", RunId: "old", Pid: pid},
		{Version: rpc.Version, WorkspaceId: "project", RunId: "run", Pid: pid + 1},
	} {
		if conn, err := host.Connect(ctx, path, stale); err == nil {
			conn.Close()
			t.Fatalf("accepted stale identity %v", stale)
		}
	}
	if err := os.Chmod(path, 0666); err != nil {
		t.Fatal(err)
	}
	if conn, err := host.Connect(ctx, path, expected); err == nil {
		conn.Close()
		t.Fatal("connected through a public socket")
	}
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
}
