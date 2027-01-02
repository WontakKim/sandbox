package host_test

import (
	"context"
	"net"
	"os"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/encoding/protowire"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/host"
)

func connect(t *testing.T, handler host.HostServer) (context.Context, host.HostClient) {
	t.Helper()
	server, err := host.NewServer("project", "run", handler)
	if err != nil {
		t.Fatal(err)
	}
	listener := bufconn.Listen(65536)
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) {
		return listener.DialContext(ctx)
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	t.Cleanup(cancel)
	return ctx, host.NewHostClient(conn)
}

func TestBounds(t *testing.T) {
	ctx, client := connect(t, host.UnimplementedHostServer{})
	// Bypass the client's own send limit. Unrecognized fields count too.
	const limit = 1 << 20
	for _, payload := range []int{1, limit} {
		hello := &rpc.Hello{Version: rpc.Version}
		tag := protowire.AppendTag(nil, 1234, protowire.BytesType)
		hello.ProtoReflect().SetUnknown(protowire.AppendBytes(tag, make([]byte, payload)))
		_, err := client.Handshake(ctx, hello, grpc.MaxCallSendMsgSize(limit*2))
		if payload < limit && err != nil || payload >= limit && status.Code(err) != codes.ResourceExhausted {
			t.Fatalf("%d bytes: %v", payload, err)
		}
	}
}

func TestHostHandshake(t *testing.T) {
	ctx, client := connect(t, host.UnimplementedHostServer{})
	// Version 1 clients cannot interpret build progress frames.
	for _, version := range []uint32{0, 1, rpc.Version + 1} {
		if _, err := client.Handshake(ctx, &rpc.Hello{Version: version}); status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("version %d: %v", version, err)
		}
	}
	identity, err := client.Handshake(ctx, &rpc.Hello{Version: rpc.Version})
	want := &host.Identity{Version: rpc.Version, WorkspaceId: "project", RunId: "run", Pid: int64(os.Getpid())}
	if err != nil || !proto.Equal(identity, want) {
		t.Fatalf("handshake returned %v, %v; want %v", identity, err, want)
	}
}
