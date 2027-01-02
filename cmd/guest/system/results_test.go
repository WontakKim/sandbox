package system

import (
	"context"
	"errors"
	"io"
	"strings"
	"syscall"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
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

type countedMachine struct {
	fakeMachine
	executions int
}

func (m *countedMachine) execute(_ context.Context, p *guest.Process, stream guest.Guest_ExecuteServer) (*rpc.Exit, error) {
	m.executions++
	if err := stream.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: p.ProcessId}}}); err != nil {
		return nil, err
	}
	return &rpc.Exit{Status: &rpc.Exit_Code{Code: 23}}, nil
}

type resultStream struct {
	session
	result      *guest.Result
	deliveryErr error
}

func (s *resultStream) Send(event *guest.ExecuteEvent) error {
	if result := event.GetResult(); result != nil {
		s.result = result
		return s.deliveryErr
	}
	return nil
}

func TestExecuteAfterLostReply(t *testing.T) {
	ctx := t.Context()
	m := &countedMachine{}
	s := newService(guest.Mode_RUNTIME, m)
	digest := "sha256:" + strings.Repeat("b", 64)
	apply(t, s, "cfg", &guest.Mutation{Action: &guest.Mutation_Configure{Configure: &guest.Configure{}}}, true)
	apply(t, s, "mount", &guest.Mutation{Action: &guest.Mutation_MountImage{MountImage: &guest.MountImage{ManifestDigest: digest, Tag: "images"}}}, true)
	apply(t, s, "create", &guest.Mutation{Action: &guest.Mutation_CreateContainer{CreateContainer: &guest.CreateContainer{ContainerId: "container", ManifestDigest: digest}}}, true)

	p := &guest.Process{Operation: operation("task"), ContainerId: "container", ProcessId: "process", Args: []string{"cmd"}}
	newStream := func() *resultStream {
		return &resultStream{session: session{ctx: ctx, p: proto.CloneOf(p)}}
	}
	first := newStream()
	first.deliveryErr = io.ErrClosedPipe
	if err := s.Execute(first); err == nil || first.result.GetExit().GetCode() != 23 || m.executions != 1 {
		t.Fatalf("lost reply: result=%v executions=%d err=%v", first.result, m.executions, err)
	}
	resubmit := func() {
		t.Helper()
		err := s.Execute(newStream())
		if m.executions != 1 {
			t.Fatalf("duplicate submission ran the command: executions=%d err=%v", m.executions, err)
		}
	}
	checkRetained := func() {
		t.Helper()
		got, err := s.GetOperation(ctx, p.Operation)
		if err != nil || !proto.Equal(got.GetOperation(), p.Operation) || got.GetExit().GetCode() != 23 {
			t.Fatalf("expected retained exit: %v, %v", got, err)
		}
	}
	checkRetained()
	resubmit()
	checkRetained()
	if _, err := s.Acknowledge(ctx, p.Operation); err != nil {
		t.Fatal(err)
	}
	resubmit()
	got, err := s.GetOperation(ctx, p.Operation)
	if err != nil || got.GetUnknown() == nil || !proto.Equal(got.GetOperation(), p.Operation) {
		t.Fatalf("expected released result after ACK: %v, %v", got, err)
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
