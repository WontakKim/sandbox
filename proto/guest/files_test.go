package guest_test

import (
	"io"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/guest"
)

type filePeer struct{ guest.UnimplementedGuestServer }

func (filePeer) ShareFiles(stream guest.Guest_ShareFilesServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	if frame.GetOffer().GetContainerId() != "ct" {
		return status.Error(codes.DataLoss, "lost file offer")
	}
	return stream.Send(&guest.FileRequest{Kind: guest.FileRequest_READY})
}

func TestFileStreamRequiresRuntimeBoot(t *testing.T) {
	for _, tc := range []struct {
		mode      guest.Mode
		version   uint32
		run, boot string
		code      codes.Code
	}{
		{guest.Mode_RUNTIME, rpc.Version, "run", "boot", codes.OK},
		{guest.Mode_PREPARATION, rpc.Version, "run", "boot", codes.PermissionDenied},
		{guest.Mode_BUILDER, rpc.Version, "run", "boot", codes.PermissionDenied},
		{guest.Mode_RUNTIME, rpc.Version + 1, "run", "boot", codes.FailedPrecondition},
		{guest.Mode_RUNTIME, rpc.Version, "other", "boot", codes.FailedPrecondition},
		{guest.Mode_RUNTIME, rpc.Version, "run", "stale", codes.FailedPrecondition},
	} {
		ctx, client := connect(t, tc.mode, filePeer{})
		stream, err := client.ShareFiles(ctx)
		if err != nil {
			t.Fatal(err)
		}
		id := &guest.Identity{Mode: tc.mode, Version: tc.version, RunId: tc.run, BootId: tc.boot}
		if err := stream.Send(&guest.FileReply{Offer: &guest.FileOffer{Identity: id, ContainerId: "ct"}}); err != nil && err != io.EOF {
			t.Fatal(err)
		}
		reply, err := stream.Recv()
		if status.Code(err) != tc.code || err == nil && reply.Kind != guest.FileRequest_READY {
			t.Errorf("%v: %v, %v; want %s", id, reply, err, tc.code)
		}
	}
}
