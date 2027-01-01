package system

import (
	"context"
	"errors"
	"strings"
	"sync"
	"syscall"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/guest/bootstrap"
	"sbx/proto"
	"sbx/proto/guest"
)

// The protocol checks run and boot identity before dispatch. A nil result is
// an acknowledged ID: forget the outcome without permitting a second launch.
type results struct {
	guest.UnimplementedGuestServer
	mu   sync.Mutex
	byID map[string]*guest.Result
}

func newResults() *results { return &results{byID: make(map[string]*guest.Result)} }

func (r *results) begin(op *guest.Operation) error {
	if !bootstrap.ValidID(op.GetId()) {
		return status.Error(codes.InvalidArgument, "invalid operation ID")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, ok := r.byID[op.Id]; ok {
		return status.Error(codes.AlreadyExists, "operation already submitted; query its result")
	}
	if len(r.byID) >= 1<<16 {
		return status.Error(codes.ResourceExhausted, "guest operation limit reached")
	}
	r.byID[op.Id] = &guest.Result{Operation: op, Outcome: &guest.Result_Pending{Pending: &rpc.Empty{}}}
	return nil
}

func (r *results) finish(op *guest.Operation, exit *rpc.Exit, err error) *guest.Result {
	result := &guest.Result{Operation: op}
	switch {
	case err != nil:
		message := err.Error()
		if len(message) > 2048 {
			message = message[:2048]
		}
		result.Outcome = &guest.Result_Failure{Failure: &guest.Failure{Message: strings.ToValidUTF8(message, "?"), NoSpace: errors.Is(err, syscall.ENOSPC)}}
	case exit != nil:
		result.Outcome = &guest.Result_Exit{Exit: exit}
	default:
		result.Outcome = &guest.Result_Done{Done: &rpc.Empty{}}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.byID[op.Id] = result
	return result
}

func (r *results) GetOperation(_ context.Context, op *guest.Operation) (*guest.Result, error) {
	if !bootstrap.ValidID(op.GetId()) {
		return nil, status.Error(codes.InvalidArgument, "invalid operation ID")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if v := r.byID[op.Id]; v != nil {
		return v, nil
	}
	return &guest.Result{Operation: op, Outcome: &guest.Result_Unknown{Unknown: &rpc.Empty{}}}, nil
}

func (r *results) Acknowledge(_ context.Context, op *guest.Operation) (*rpc.Empty, error) {
	if !bootstrap.ValidID(op.GetId()) {
		return nil, status.Error(codes.InvalidArgument, "invalid operation ID")
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	v, ok := r.byID[op.Id]
	if !ok || v.GetPending() != nil {
		return nil, status.Error(codes.FailedPrecondition, "no completed operation")
	}
	r.byID[op.Id] = nil
	return &rpc.Empty{}, nil
}
