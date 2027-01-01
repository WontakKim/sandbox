package guest_test

import (
	"bytes"
	"io"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/guest"
)

type forwardGuest struct{ guest.UnimplementedGuestServer }

func (forwardGuest) Forward(stream guest.Guest_ForwardServer) error {
	port, err := guest.ReadForwardPort(stream, &guest.Network{Forward: []uint32{3000, 5173}})
	if err != nil {
		return err
	}
	if port != 5173 {
		return status.Errorf(codes.DataLoss, "wrong port %d", port)
	}
	request, err := stream.Recv()
	if err != nil {
		return err
	}
	if _, err := stream.Recv(); err != io.EOF {
		return status.Error(codes.DataLoss, "missing client half-close")
	}
	return stream.Send(&guest.ForwardReply{Data: request.GetData()})
}

func TestGuestForward(t *testing.T) {
	data := []byte{0, 255, 17}
	chunk := &guest.ForwardRequest{Frame: &guest.ForwardRequest_Data{Data: data}}
	open := &guest.ForwardRequest{Frame: &guest.ForwardRequest_Port{Port: 5173}}
	for _, test := range []struct {
		mode  guest.Mode
		first *guest.ForwardRequest
		code  codes.Code
	}{
		{guest.Mode_RUNTIME, open, codes.OK},
		{guest.Mode_RUNTIME, &guest.ForwardRequest{Frame: &guest.ForwardRequest_Port{Port: 3001}}, codes.PermissionDenied},
		{guest.Mode_RUNTIME, &guest.ForwardRequest{Frame: &guest.ForwardRequest_Port{Port: 65536 + 5173}}, codes.InvalidArgument},
		{guest.Mode_RUNTIME, chunk, codes.InvalidArgument},
		{guest.Mode_PREPARATION, open, codes.PermissionDenied},
		{guest.Mode_BUILDER, open, codes.PermissionDenied},
	} {
		ctx, client := connect(t, test.mode, forwardGuest{})
		stream, err := client.Forward(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if err := stream.Send(test.first); err != nil && err != io.EOF {
			t.Fatal(err)
		}
		if test.code == codes.OK {
			if err := stream.Send(chunk); err != nil {
				t.Fatal(err)
			}
		}
		if err := stream.CloseSend(); err != nil {
			t.Fatal(err)
		}
		got, err := stream.Recv()
		if status.Code(err) != test.code || (test.code == codes.OK && !bytes.Equal(got.GetData(), data)) {
			t.Errorf("%s %v: got %v, %v; want %v", test.mode, test.first, got, err, test.code)
		}
	}
}
