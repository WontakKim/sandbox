package guest_test

import (
	"context"
	"sync/atomic"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/guest"
)

func operation(id string) *guest.Operation {
	return &guest.Operation{RunId: "run", BootId: "boot", Id: id}
}

type controlGuest struct {
	guest.UnimplementedGuestServer
	want   *guest.Mutation
	called atomic.Bool
}

func (g *controlGuest) Apply(_ context.Context, request *guest.Mutation) (*guest.Result, error) {
	g.called.Store(true)
	if !proto.Equal(request, g.want) {
		return nil, status.Errorf(codes.DataLoss, "received %v; want %v", request, g.want)
	}
	return &guest.Result{Operation: request.Operation, Outcome: &guest.Result_Done{Done: &rpc.Empty{}}}, nil
}

func TestGuestControl(t *testing.T) {
	network := &guest.Network{AddressCidr: "192.168.127.2/24", Gateway: "192.168.127.1", Dns: "192.168.127.1"}
	disk := &guest.Disk{Id: "ephemeral", SizeBytes: 8 << 30, Kind: guest.Disk_NEW}
	configure := &guest.Mutation{Operation: operation("configure"), Action: &guest.Mutation_Configure{Configure: &guest.Configure{Disk: disk, Network: network}}}
	clone := &guest.Disk{Id: "root", SizeBytes: 4 << 30, Kind: guest.Disk_PARENT}
	prepare := &guest.Mutation{Operation: operation("prepare"), Action: &guest.Mutation_Prepare{Prepare: &guest.Prepare{
		Tag: "approved", ManifestDigest: "digest", Layers: []*guest.Layer{
			{Digest: "first", SizeBytes: 22, DiffId: "uncompressed1", MediaType: "application/vnd.oci.image.layer.v1.tar+gzip"},
			{Digest: "second", SizeBytes: 33, DiffId: "uncompressed2", MediaType: "application/vnd.oci.image.layer.v1.tar"},
		},
	}}}
	image := &guest.Mutation{Operation: operation("mount"), Action: &guest.Mutation_MountImage{MountImage: &guest.MountImage{Tag: "images", ManifestDigest: "digest"}}}
	container := &guest.Mutation{Operation: operation("create"), Action: &guest.Mutation_CreateContainer{CreateContainer: &guest.CreateContainer{
		ContainerId: "container", ManifestDigest: "digest", User: "sandbox", AgentPort: 1234,
		Mounts: []*guest.Mount{
			{Tag: "project", Target: "/workspace", Kind: guest.Mount_PROJECT, Writable: true},
			{Tag: "share", Target: "/reference", Kind: guest.Mount_DIRECTORY},
			{Tag: "files", RelativePath: "known_hosts", Target: "/home/sandbox/.ssh/known_hosts", Kind: guest.Mount_FILE},
		},
	}}}
	stop := &guest.Mutation{Operation: operation("kill"), Action: &guest.Mutation_StopProcess{StopProcess: &guest.StopProcess{ProcessId: "process"}}}
	remove := &guest.Mutation{Operation: operation("remove"), Action: &guest.Mutation_StopContainer{StopContainer: &guest.StopContainer{ContainerId: "container"}}}
	shutdown := &guest.Mutation{Operation: operation("shutdown"), Action: &guest.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}
	for _, test := range []struct {
		mode    guest.Mode
		request *guest.Mutation
		code    codes.Code
	}{
		{guest.Mode_RUNTIME, configure, codes.OK},
		{guest.Mode_BUILDER, configure, codes.OK},
		{guest.Mode_PREPARATION, &guest.Mutation{Operation: operation("clone"), Action: &guest.Mutation_Configure{Configure: &guest.Configure{Disk: clone}}}, codes.OK},
		{guest.Mode_PREPARATION, prepare, codes.OK},
		{guest.Mode_RUNTIME, image, codes.OK},
		{guest.Mode_RUNTIME, container, codes.OK},
		{guest.Mode_RUNTIME, stop, codes.OK},
		{guest.Mode_RUNTIME, remove, codes.OK},
		{guest.Mode_BUILDER, shutdown, codes.OK},
		{guest.Mode_PREPARATION, configure, codes.PermissionDenied},
		{guest.Mode_RUNTIME, prepare, codes.PermissionDenied},
		{guest.Mode_BUILDER, prepare, codes.PermissionDenied},
		{guest.Mode_PREPARATION, container, codes.PermissionDenied},
		{guest.Mode_BUILDER, image, codes.PermissionDenied},
		{guest.Mode_RUNTIME, &guest.Mutation{Action: stop.Action}, codes.InvalidArgument},
		{guest.Mode_RUNTIME, &guest.Mutation{Operation: operation(""), Action: stop.Action}, codes.InvalidArgument},
		{guest.Mode_RUNTIME, &guest.Mutation{Operation: operation("missing")}, codes.InvalidArgument},
		{guest.Mode_RUNTIME, &guest.Mutation{Operation: &guest.Operation{Id: "wrong", RunId: "other", BootId: "boot"}, Action: stop.Action}, codes.FailedPrecondition},
		{guest.Mode_RUNTIME, &guest.Mutation{Operation: &guest.Operation{Id: "wrong", RunId: "run", BootId: "old"}, Action: stop.Action}, codes.FailedPrecondition},
	} {
		handler := &controlGuest{want: test.request}
		ctx, client := connect(t, test.mode, handler)
		got, err := client.Apply(ctx, test.request)
		if status.Code(err) != test.code || handler.called.Load() != (test.code == codes.OK) {
			t.Errorf("%s %v: called=%t, err=%v; want %v", test.mode, test.request, handler.called.Load(), err, test.code)
		}
		if test.code == codes.OK && (got.GetDone() == nil || !proto.Equal(got.GetOperation(), test.request.Operation)) {
			t.Errorf("%s %v: wrong operation result %v", test.mode, test.request, got)
		}
	}
}
