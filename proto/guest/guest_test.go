package guest_test

import (
	"context"
	"net"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/guest"
)

func connect(t *testing.T, mode guest.Mode, handler guest.GuestServer) (context.Context, guest.GuestClient) {
	t.Helper()
	server, err := guest.NewServer(mode, "run", "boot", handler)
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
	return ctx, guest.NewGuestClient(conn)
}

func TestGuestHandshake(t *testing.T) {
	if _, err := guest.NewServer(0, "run", "boot", guest.UnimplementedGuestServer{}); err == nil {
		t.Fatal("accepted an unspecified mode")
	}
	for _, mode := range []guest.Mode{guest.Mode_RUNTIME, guest.Mode_PREPARATION, guest.Mode_BUILDER} {
		ctx, client := connect(t, mode, guest.UnimplementedGuestServer{})
		if _, err := client.Handshake(ctx, &rpc.Hello{Version: rpc.Version + 1}); status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("%s accepted another protocol version: %v", mode, err)
		}
		want := &guest.Identity{Version: rpc.Version, RunId: "run", BootId: "boot", Mode: mode}
		for _, boot := range []string{"", "boot"} {
			got, err := guest.Verify(ctx, client, mode, "run", boot)
			if err != nil || !proto.Equal(want, got) {
				t.Fatalf("got %v, %v; want %v", got, err, want)
			}
		}
		for _, mismatch := range []struct {
			mode      guest.Mode
			run, boot string
		}{{mode, "other", "boot"}, {mode, "run", "stale"}, {0, "run", "boot"}} {
			if _, err := guest.Verify(ctx, client, mismatch.mode, mismatch.run, mismatch.boot); err == nil {
				t.Fatalf("%s matched %v", mode, mismatch)
			}
		}
	}
}
