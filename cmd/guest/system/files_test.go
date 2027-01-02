package system

import (
	"context"
	"io"
	"net"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/test/bufconn"

	"sbx/proto"
	"sbx/proto/guest"
)

func TestContainerFileLifetime(t *testing.T) {
	s := newService(guest.Mode_RUNTIME, &fakeMachine{})
	server, err := guest.NewServer(guest.Mode_RUNTIME, "run", "boot", s)
	if err != nil {
		t.Fatal(err)
	}
	defer server.Stop()
	listener := bufconn.Listen(65536)
	go server.Serve(listener)
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return listener.DialContext(ctx) })
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	client := guest.NewGuestClient(conn)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	id, err := guest.Verify(ctx, client, guest.Mode_RUNTIME, "run", "")
	if err != nil {
		t.Fatal(err)
	}
	file := &guest.Mount{FileId: "token", Kind: guest.Mount_FILE, Target: "/mnt/file"}
	open := func(ct string, accepted bool, mounts ...*guest.Mount) guest.Guest_ShareFilesClient {
		t.Helper()
		stream, err := client.ShareFiles(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if err = stream.Send(&guest.FileReply{Offer: &guest.FileOffer{Identity: id, ContainerId: ct, Files: mounts}}); err != nil && err != io.EOF {
			t.Fatal(err)
		}
		ready, err := stream.Recv()
		if (err == nil && ready.GetKind() == guest.FileRequest_READY) != accepted || ctx.Err() != nil {
			t.Fatalf("offer %s: ready=%v, err=%v", ct, ready, err)
		}
		return stream
	}
	closed := func(stream guest.Guest_ShareFilesClient) {
		t.Helper()
		if _, err := stream.Recv(); err != io.EOF {
			t.Fatal("file stream did not close cleanly", err)
		}
	}
	digest := "sha256:" + strings.Repeat("c", 64)
	create := func(op, ct string, m *guest.Mount, ok bool) {
		t.Helper()
		apply(t, s, op, &guest.Mutation{Action: &guest.Mutation_CreateContainer{CreateContainer: &guest.CreateContainer{ContainerId: ct, ManifestDigest: digest, Mounts: []*guest.Mount{m}}}}, ok)
	}
	open("ct", false, file)
	apply(t, s, "cfg", &guest.Mutation{Action: &guest.Mutation_Configure{Configure: &guest.Configure{}}}, true)
	apply(t, s, "image", &guest.Mutation{Action: &guest.Mutation_MountImage{MountImage: &guest.MountImage{ManifestDigest: digest, Tag: "images"}}}, true)
	open("ct", false, file, file)
	open("ct", false, &guest.Mount{Kind: guest.Mount_DIRECTORY, Tag: "parent"})
	create("none", "ct", file, false)
	for _, m := range []*guest.Mount{
		{FileId: "other", Kind: guest.Mount_FILE, Target: file.Target},
		{FileId: file.FileId, Kind: guest.Mount_FILE, Target: "/mnt/other"},
		{FileId: file.FileId, Kind: guest.Mount_FILE, Target: file.Target, Writable: true},
	} {
		stream := open("ct", true, file)
		create("change-"+m.FileId+strings.ReplaceAll(m.Target, "/", "-"), "ct", m, false)
		closed(stream)
	}
	active := open("ct", true, file)
	open("ct", false, file)
	create("wrong", "foreign", file, false)
	create("create", "ct", file, true)
	open("ct", false, file)
	apply(t, s, "stop", &guest.Mutation{Action: &guest.Mutation_StopContainer{StopContainer: &guest.StopContainer{ContainerId: "ct"}}}, true)
	closed(active)
	pending := open("pending", true, file)
	apply(t, s, "shutdown", &guest.Mutation{Action: &guest.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}, true)
	closed(pending)
	open("late", false, file)
}
