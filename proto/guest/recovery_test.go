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

type recoveryGuest struct {
	guest.UnimplementedGuestServer
	result *guest.Result
	acks   atomic.Int32
}

func (g *recoveryGuest) GetOperation(_ context.Context, op *guest.Operation) (*guest.Result, error) {
	if !proto.Equal(op, g.result.Operation) {
		return nil, status.Error(codes.DataLoss, "wrong lookup key")
	}
	return g.result, nil
}

func (g *recoveryGuest) Acknowledge(_ context.Context, op *guest.Operation) (*rpc.Empty, error) {
	g.acks.Add(1)
	if !proto.Equal(op, g.result.Operation) {
		return nil, status.Error(codes.DataLoss, "wrong ACK key")
	}
	return &rpc.Empty{}, nil
}

func TestGuestRecovery(t *testing.T) {
	for _, result := range []*guest.Result{
		{Operation: operation("running"), Outcome: &guest.Result_Pending{Pending: &rpc.Empty{}}},
		{Operation: operation("lost"), Outcome: &guest.Result_Unknown{Unknown: &rpc.Empty{}}},
		{Operation: operation("prepare"), Outcome: &guest.Result_Failure{Failure: &guest.Failure{Message: "disk full", NoSpace: true}}},
		{Operation: operation("exit"), Outcome: &guest.Result_Exit{Exit: &rpc.Exit{Status: &rpc.Exit_Code{Code: 23}}}},
		{Operation: operation("stop"), Outcome: &guest.Result_Done{Done: &rpc.Empty{}}},
	} {
		peer := &recoveryGuest{result: result}
		ctx, client := connect(t, guest.Mode_RUNTIME, peer)
		stale := proto.CloneOf(result.Operation)
		stale.BootId = "old"
		if _, err := client.GetOperation(ctx, stale); status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("stale lookup: %v", err)
		}
		if _, err := client.Acknowledge(ctx, stale); status.Code(err) != codes.FailedPrecondition {
			t.Fatalf("stale ACK: %v", err)
		}
		for range 2 {
			got, err := client.GetOperation(ctx, result.Operation)
			if err != nil || !proto.Equal(got, result) || peer.acks.Load() != 0 {
				t.Fatalf("lookup %v: got %v, %v; ACKs=%d", result, got, err, peer.acks.Load())
			}
		}
		if result.GetUnknown() == nil && result.GetPending() == nil {
			if _, err := client.Acknowledge(ctx, result.Operation); err != nil || peer.acks.Load() != 1 {
				t.Fatalf("ACK %v: %v; ACKs=%d", result, err, peer.acks.Load())
			}
		}
	}
}
