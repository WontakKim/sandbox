package workspace

import (
	"errors"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
	"sbx/cmd/host/builder"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func TestCommandLimit(t *testing.T) {
	identity := &wire.Identity{RunId: strings.Repeat("1", 32), BootId: "test-boot"}
	p := &wire.Process{ProcessId: "proc", ContainerId: "container", Args: []string{"true", strings.Repeat("a", rpc.MaxMessageBytes)}, Terminal: &rpc.Window{Rows: 23, Columns: 80}}
	wireSize := func() int {
		request := proto.CloneOf(p)
		request.Operation = &wire.Operation{RunId: identity.RunId, BootId: identity.BootId, Id: strings.Repeat("b", 32)}
		data, err := proto.Marshal(&wire.ExecuteRequest{Frame: &wire.ExecuteRequest_Process{Process: request}})
		checkRequest(t, err)
		return len(data)
	}
	p.Args[1] = p.Args[1][:2*rpc.MaxMessageBytes-wireSize()]
	if wireSize() != rpc.MaxMessageBytes || !fitsCommand(p, identity) || p.Operation != nil {
		t.Fatal("maximum valid command rejected or numbered before journaling")
	}
	p.Args[1] += "b"
	if fitsCommand(p, identity) {
		t.Fatal("accepted oversized ExecuteRequest")
	}
	p.Args[1] = "ok"
	p.Terminal.ProtoReflect().SetUnknown([]byte{0x18, 1})
	if fitsCommand(p, identity) {
		t.Fatal("accepted unknown terminal field")
	}
}

func TestSafeFailure(t *testing.T) {
	for _, test := range []struct {
		cause error
		hint  string
	}{
		{state.ErrUnknown, "not confirmed"}, {guest.ErrAck, "acknowledgement"}, {image.ErrCommitUncertain, "sbx images"}, {builder.ErrSolve, "Containerfile"}, {image.ErrUnpack, "layers"}, {nil, "check permissions"},
	} {
		err := failure(errors.Join(errors.New("/private/secret"), test.cause), "check permissions")
		if err == nil || !strings.Contains(err.Error(), test.hint) || strings.Contains(err.Error(), "secret") {
			t.Errorf("%v: %v", test.cause, err)
		}
	}
}
