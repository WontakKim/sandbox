package host_test

import (
	"io"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto"
	"sbx/proto/host"
)

type executionHost struct {
	host.UnimplementedHostServer
	requests []*host.ExecuteRequest
	events   []*host.ExecuteEvent
}

func (h executionHost) Execute(stream host.Host_ExecuteServer) error {
	for i, want := range h.requests {
		got, err := stream.Recv()
		if err != nil || !proto.Equal(got, want) {
			return status.Errorf(codes.DataLoss, "request %d: %v, %v; want %v", i, got, err, want)
		}
		if err := stream.Send(h.events[i]); err != nil {
			return err
		}
	}
	return nil
}

func TestApproval(t *testing.T) {
	for _, test := range []struct {
		kind   host.Prompt_Kind
		choice host.Decision_Choice
		valid  bool
	}{
		{host.Prompt_PROJECT_TRUST, host.Decision_TRUST, true},
		{host.Prompt_PROJECT_TRUST, host.Decision_RESTRICT, true},
		{host.Prompt_PROJECT_TRUST, host.Decision_CANCEL, true},
		{host.Prompt_PROJECT_TRUST, host.Decision_APPROVE, false},
		{host.Prompt_HOST_ACCESS, host.Decision_APPROVE, true},
		{host.Prompt_HOST_ACCESS, host.Decision_TRUST, false},
		{host.Prompt_CONFIRM, host.Decision_APPROVE, true},
		{host.Prompt_CONFIRM, host.Decision_CANCEL, true},
		{host.Prompt_CONFIRM, 0, false},
		{0, host.Decision_APPROVE, false},
	} {
		prompt := &host.Prompt{Id: "current", Kind: test.kind}
		decision := &host.Decision{PromptId: "current", Choice: test.choice}
		if prompt.IsValidReply(decision) != test.valid {
			t.Errorf("%s for %s: want valid=%t", test.choice, test.kind, test.valid)
		}
		decision.PromptId = "stale"
		if prompt.IsValidReply(decision) {
			t.Errorf("accepted stale reply to %s", test.kind)
		}
	}
}

func TestHostExecution(t *testing.T) {
	for _, command := range []host.Launch_Command{host.Launch_RUN, host.Launch_SHELL, host.Launch_EXEC} {
		launch := &host.Launch{
			OperationId: "operation", Workspace: "/project", Command: command, Image: "ruby",
			Isolated: true, NoConfig: command == host.Launch_SHELL, Forward: []uint32{3000, 5173}, Reverse: []uint32{8080},
			Terminal: &rpc.Window{Rows: 30, Columns: 80},
		}
		if command != host.Launch_SHELL {
			launch.Args = []string{"ruby", "--", "a b", ""}
		}
		requests := []*host.ExecuteRequest{
			{Frame: &host.ExecuteRequest_Launch{Launch: launch}},
			{Frame: &host.ExecuteRequest_Decision{Decision: &host.Decision{PromptId: "first", Choice: host.Decision_TRUST}}},
			{Frame: &host.ExecuteRequest_Decision{Decision: &host.Decision{PromptId: "second", Choice: host.Decision_APPROVE}}},
			{Frame: &host.ExecuteRequest_Environment{Environment: &host.EnvironmentValues{Values: map[string]string{"MODE": "a b", "EMPTY": ""}}}},
			{Frame: &host.ExecuteRequest_Input{Input: &rpc.Input{Data: &rpc.Input_Stdin{Stdin: []byte{0, 255}}}}},
			{Frame: &host.ExecuteRequest_Input{Input: &rpc.Input{Data: &rpc.Input_Resize{Resize: &rpc.Window{Rows: 40, Columns: 100}}}}},
			{Frame: &host.ExecuteRequest_Input{Input: &rpc.Input{Data: &rpc.Input_Signal{Signal: 2}}}},
			{Frame: &host.ExecuteRequest_Input{Input: &rpc.Input{Data: &rpc.Input_Eof{Eof: &rpc.Empty{}}}}},
		}
		events := []*host.ExecuteEvent{
			{Frame: &host.ExecuteEvent_Prompt{Prompt: &host.Prompt{Id: "first", Kind: host.Prompt_PROJECT_TRUST, Text: "Trust project?"}}},
			{Frame: &host.ExecuteEvent_Prompt{Prompt: &host.Prompt{Id: "second", Kind: host.Prompt_HOST_ACCESS, Text: "Share directory?"}}},
			{Frame: &host.ExecuteEvent_Environment{Environment: &host.EnvironmentRequest{Names: []string{"MODE", "EMPTY"}}}},
			{Frame: &host.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: "process"}}},
			{Frame: &host.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stdout{Stdout: []byte{0, 255}}}}},
			{Frame: &host.ExecuteEvent_Output{Output: &rpc.Output{Data: &rpc.Output_Stderr{Stderr: []byte("error")}}}},
			{Frame: &host.ExecuteEvent_Progress{Progress: "Draining output"}},
			{Frame: &host.ExecuteEvent_Exit{Exit: &rpc.Exit{Status: &rpc.Exit_Code{Code: 0}}}},
		}
		if launch.NoConfig {
			requests = append(requests[:1], requests[4:]...)
			events = events[3:]
		}
		ctx, client := connect(t, executionHost{requests: requests, events: events})
		stream, err := client.Execute(ctx)
		if err != nil {
			t.Fatal(err)
		}
		for i, request := range requests {
			if err := stream.Send(request); err != nil {
				t.Fatal(err)
			}
			got, err := stream.Recv()
			if err != nil || !proto.Equal(got, events[i]) {
				t.Fatalf("%s event %d: %v, %v; want %v", command, i, got, err, events[i])
			}
		}
		if _, err := stream.Recv(); err != io.EOF {
			t.Fatalf("Execute ended with %v", err)
		}
	}
}
