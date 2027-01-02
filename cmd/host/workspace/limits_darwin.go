package workspace

import (
	"context"
	"errors"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func fitsCommand(process *wire.Process, id *wire.Identity) bool {
	if t := process.Terminal; t != nil && (!t.IsValid() || len(t.ProtoReflect().GetUnknown()) != 0) {
		return false
	}
	// The journal assigns an operation ID of the same length as the run ID.
	p := proto.CloneOf(process)
	p.Operation = &wire.Operation{RunId: id.RunId, BootId: id.BootId, Id: id.RunId}
	return proto.Size(&wire.ExecuteRequest{Frame: &wire.ExecuteRequest_Process{Process: p}}) <= rpc.MaxMessageBytes
}

// Lower layers can include local paths, recipe text or untrusted diagnostics.
func failure(err error, message string) error {
	switch {
	case errors.Is(err, image.ErrCommitUncertain):
		message = "Image index replaced, but disk sync was not confirmed. Check sbx images before trying again."
	case errors.Is(err, state.ErrUnknown):
		message = "Operation outcome not confirmed. Check sbx ls, sbx ps and sbx images before trying again."
	case errors.Is(err, guest.ErrAck):
		message = "Result saved, but acknowledgement not confirmed. Check the outcome before trying again."
	case errors.Is(err, context.Canceled):
		return status.Error(codes.Canceled, "request canceled")
	case errors.Is(err, builder.ErrSolve):
		message = builder.ErrSolve.Error()
	case errors.Is(err, image.ErrUnpack):
		message = image.ErrUnpack.Error()
	}
	return status.Error(codes.FailedPrecondition, message)
}
