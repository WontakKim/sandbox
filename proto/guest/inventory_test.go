package guest_test

import (
	"context"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/guest"
)

type inventoryGuest struct{ guest.UnimplementedGuestServer }

func (inventoryGuest) Inventory(context.Context, *rpc.Empty) (*guest.InventoryReply, error) {
	network := &guest.Network{Forward: []uint32{5173, 3000}}
	return &guest.InventoryReply{
		ListeningForward: network.ListeningForwardPorts([]uint32{9090, 3000}),
		ContainerIds:     []string{"a", "b"},
		Processes:        []*guest.RunningProcess{{ContainerId: "b", ProcessId: "p"}},
	}, nil
}

func TestGuestInventory(t *testing.T) {
	for _, mode := range []guest.Mode{guest.Mode_BUILDER, guest.Mode_PREPARATION} {
		ctx, client := connect(t, mode, inventoryGuest{})
		if _, err := client.Inventory(ctx, &rpc.Empty{}); status.Code(err) != codes.PermissionDenied {
			t.Errorf("%s inventory: %v", mode, err)
		}
	}
	ctx, client := connect(t, guest.Mode_RUNTIME, inventoryGuest{})
	got, err := client.Inventory(ctx, &rpc.Empty{})
	want := &guest.InventoryReply{
		ListeningForward: []uint32{3000},
		ContainerIds:     []string{"a", "b"},
		Processes:        []*guest.RunningProcess{{ContainerId: "b", ProcessId: "p"}},
	}
	if err != nil || !proto.Equal(got, want) {
		t.Fatalf("inventory: %v, %v; want %v", got, err, want)
	}
}
