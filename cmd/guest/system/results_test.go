package system

import (
	"errors"
	"strings"
	"syscall"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto/guest"
)

func TestOperationRetention(t *testing.T) {
	ctx := t.Context()
	results := newResults()
	op := &guest.Operation{Id: "task-1", RunId: "run", BootId: "boot"}
	lookup := func() *guest.Result {
		t.Helper()
		r, err := results.GetOperation(ctx, op)
		if err != nil || !proto.Equal(r.Operation, op) {
			t.Fatal(r, err)
		}
		return r
	}
	if lookup().GetUnknown() == nil {
		t.Fatal("missing is not success")
	}
	if err := results.begin(op); err != nil {
		t.Fatal(err)
	}
	if lookup().GetPending() == nil {
		t.Fatal("lost pending")
	}
	if _, err := results.Acknowledge(ctx, op); err == nil {
		t.Fatal("accepted pending ACK")
	}
	if err := results.begin(op); status.Code(err) != codes.AlreadyExists {
		t.Fatal("duplicate pending", err)
	}
	r := results.finish(op, nil, errors.Join(errors.New("apply layer"), syscall.ENOSPC))
	if !r.GetFailure().GetNoSpace() || !proto.Equal(lookup(), r) {
		t.Fatal(r)
	}
	if err := results.begin(op); err == nil {
		t.Fatal("replayed failed mutation")
	}
	if _, err := results.Acknowledge(ctx, op); err != nil {
		t.Fatal(err)
	}
	if lookup().GetUnknown() == nil {
		t.Fatal("retained after ACK")
	}
	if err := results.begin(op); err == nil {
		t.Fatal("replayed after ACK")
	}
	if err := results.begin(&guest.Operation{Id: strings.Repeat("x", 1<<18)}); err == nil {
		t.Fatal("unbounded operation key")
	}
}

func TestMalformedOperationCannotBeQueried(t *testing.T) {
	r := newResults()
	for _, id := range []string{"bad\x00id", strings.Repeat("o", 1<<18)} {
		op := operation(id)
		if _, err := r.GetOperation(t.Context(), op); status.Code(err) != codes.InvalidArgument {
			t.Errorf("query accepted malformed ID: %v", err)
		}
		if _, err := r.Acknowledge(t.Context(), op); status.Code(err) != codes.InvalidArgument {
			t.Errorf("ACK accepted malformed ID: %v", err)
		}
	}
}
