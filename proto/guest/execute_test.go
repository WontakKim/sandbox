package guest_test

import (
	"io"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/guest"
)

type executionGuest struct {
	guest.UnimplementedGuestServer
	process *guest.Process
	input   *rpc.Input
}

func (g executionGuest) Execute(stream guest.Guest_ExecuteServer) error {
	first, err := stream.Recv()
	if err != nil {
		return err
	}
	if !proto.Equal(first.GetProcess(), g.process) {
		return status.Error(codes.DataLoss, "wrong Process")
	}
	if err := stream.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: g.process.ProcessId}}}); err != nil {
		return err
	}
	request, err := stream.Recv()
	if err != nil {
		return err
	}
	if !proto.Equal(request.GetInput(), g.input) {
		return status.Error(codes.DataLoss, "wrong terminal input")
	}
	output := &rpc.Output{Data: &rpc.Output_Stdout{Stdout: []byte("drained")}}
	if err := stream.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Output{Output: output}}); err != nil {
		return err
	}
	exit := &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 15}}
	result := &guest.Result{Operation: g.process.Operation, Outcome: &guest.Result_Exit{Exit: exit}}
	return stream.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Result{Result: result}})
}

func TestGuestExecution(t *testing.T) {
	process := &guest.Process{
		Operation: operation("execution"), ContainerId: "container", ProcessId: "process",
		Args: []string{"ruby", "-e", "sleep 10"}, WorkingDirectory: "/workspace",
		Environment: map[string]string{"MODE": "a b"}, Terminal: &rpc.Window{Rows: 30, Columns: 80},
	}
	signal := &rpc.Input{Data: &rpc.Input_Signal{Signal: 15}}
	start := &guest.ExecuteRequest{Frame: &guest.ExecuteRequest_Process{Process: process}}
	input := &guest.ExecuteRequest{Frame: &guest.ExecuteRequest_Input{Input: signal}}
	stale := proto.CloneOf(start)
	stale.GetProcess().Operation.BootId = "old"
	missing := proto.CloneOf(start)
	missing.GetProcess().ProcessId = ""
	for _, test := range []struct {
		mode   guest.Mode
		first  *guest.ExecuteRequest
		second *guest.ExecuteRequest
		code   codes.Code
	}{
		{guest.Mode_RUNTIME, start, input, codes.OK},
		{guest.Mode_PREPARATION, start, nil, codes.PermissionDenied},
		{guest.Mode_BUILDER, start, nil, codes.PermissionDenied},
		{guest.Mode_RUNTIME, input, nil, codes.InvalidArgument},
		{guest.Mode_RUNTIME, missing, nil, codes.InvalidArgument},
		{guest.Mode_RUNTIME, stale, nil, codes.FailedPrecondition},
		{guest.Mode_RUNTIME, start, start, codes.InvalidArgument},
	} {
		ctx, client := connect(t, test.mode, executionGuest{process: process, input: signal})
		stream, err := client.Execute(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if err := stream.Send(test.first); err != nil && err != io.EOF {
			t.Fatal(err)
		}
		if test.second != nil {
			if event, err := stream.Recv(); err != nil || event.GetStarted().GetProcessId() != "process" {
				t.Fatalf("start: %v, %v", event, err)
			}
			if err := stream.Send(test.second); err != nil {
				t.Fatal(err)
			}
		}
		event, err := stream.Recv()
		if status.Code(err) != test.code {
			t.Fatalf("%s: got %v, %v; want %v", test.mode, event, err, test.code)
		}
		if test.code != codes.OK {
			continue
		}
		if string(event.GetOutput().GetStdout()) != "drained" {
			t.Fatalf("lost output: %v", event)
		}
		event, err = stream.Recv()
		result := event.GetResult()
		if err != nil || result.GetExit().GetSignal() != 15 || !proto.Equal(result.GetOperation(), process.Operation) {
			t.Fatalf("unexpected result: %v, %v", event, err)
		}
		if _, err := stream.Recv(); err != io.EOF {
			t.Fatalf("Execute ended with %v", err)
		}
	}
}
