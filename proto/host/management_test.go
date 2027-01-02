package host_test

import (
	"context"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/proto/host"
)

type changeHost struct {
	host.UnimplementedHostServer
	change *host.Change
}

func (h changeHost) Change(stream host.Host_ChangeServer) error {
	request, err := stream.Recv()
	if err != nil || !proto.Equal(request.GetChange(), h.change) {
		return status.Errorf(codes.DataLoss, "received change %v, %v; want %v", request, err, h.change)
	}
	prompt := &host.Prompt{Kind: host.Prompt_CONFIRM, Id: "pending", Text: "Continue?"}
	if err := stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
		return err
	}
	reply, err := stream.Recv()
	if err != nil || !prompt.IsValidReply(reply.GetDecision()) || reply.GetDecision().Choice != host.Decision_APPROVE {
		return status.Errorf(codes.DataLoss, "received decision %v, %v", reply, err)
	}
	if err := stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Progress{Progress: "Working"}}); err != nil {
		return err
	}
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Done"}})
}

func TestHostChanges(t *testing.T) {
	for _, change := range []*host.Change{
		{OperationId: "build-no-config", Action: &host.Change_Build{Build: &host.Build{Workspace: "/work", NoConfig: true}}},
		{OperationId: "build-project", Action: &host.Change_Build{Build: &host.Build{Workspace: "/work"}}},
		{OperationId: "build-image", Action: &host.Change_Build{Build: &host.Build{Workspace: "/work", Image: "ruby"}}},
		{OperationId: "stop-current", Action: &host.Change_Stop{Stop: &host.Stop{Workspace: "/work"}}},
		{OperationId: "stop-id", Action: &host.Change_Stop{Stop: &host.Stop{Id: "w"}}},
		{OperationId: "stop-all", Action: &host.Change_Stop{Stop: &host.Stop{All: true, Force: true}}},
		{OperationId: "remove", Action: &host.Change_Remove{Remove: &host.RemoveCache{Workspace: "/work", Image: "ruby"}}},
		{OperationId: "prune", Action: &host.Change_Prune{Prune: &host.PruneCache{}}},
		{OperationId: "prune-all", Action: &host.Change_Prune{Prune: &host.PruneCache{All: true}}},
		{OperationId: "revoke", Action: &host.Change_Revoke{Revoke: &host.RevokeTrust{Workspace: "/work"}}},
	} {
		ctx, client := connect(t, changeHost{change: change})
		stream, err := client.Change(ctx)
		if err != nil {
			t.Fatal(err)
		}
		if err := stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}); err != nil {
			t.Fatal(err)
		}
		event, err := stream.Recv()
		if err != nil || event.GetPrompt().GetText() != "Continue?" {
			t.Fatalf("%s prompt: %v, %v", change.OperationId, event, err)
		}
		decision := &host.Decision{PromptId: event.GetPrompt().Id, Choice: host.Decision_APPROVE}
		if err := stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: decision}}); err != nil {
			t.Fatal(err)
		}
		if event, err := stream.Recv(); err != nil || event.GetProgress() != "Working" {
			t.Fatalf("%s progress: %v, %v", change.OperationId, event, err)
		}
		if event, err := stream.Recv(); err != nil || event.GetCompleted() != "Done" {
			t.Fatalf("%s completion: %v, %v", change.OperationId, event, err)
		}
	}
}

type inspectionHost struct {
	host.UnimplementedHostServer
	query *host.InspectRequest
	reply *host.InspectReply
}

func (h inspectionHost) Inspect(_ context.Context, query *host.InspectRequest) (*host.InspectReply, error) {
	if !proto.Equal(query, h.query) {
		return nil, status.Errorf(codes.DataLoss, "received query %v; want %v", query, h.query)
	}
	return h.reply, nil
}

func TestHostInspection(t *testing.T) {
	for _, test := range []struct {
		query *host.InspectRequest
		reply *host.InspectReply
	}{
		{&host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: "w"}, &host.InspectReply{Workspaces: []*host.Workspace{
			{Id: "w", Path: "/work", Status: "recovery required", ProcessCount: 1, Forward: []uint32{3000}, Reverse: []uint32{8080}},
		}}},
		{&host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: "w", Image: "ruby"}, &host.InspectReply{Processes: []*host.Process{
			{WorkspaceId: "w", Id: "p", Image: "ruby", Command: "ruby", Isolated: true, Status: "running", StartedUnix: 1234},
		}}},
		{&host.InspectRequest{View: host.InspectRequest_IMAGES, Workspace: "/work"}, &host.InspectReply{Images: []*host.Image{
			{Source: "global", Name: "ruby", PackedBytes: proto.Uint64(1 << 33), Status: "built"},
			{Source: "workspace", Name: "current", PackedBytes: proto.Uint64(1), UnpackedBytes: proto.Uint64(2), Status: "ready"},
		}}},
		{&host.InspectRequest{View: host.InspectRequest_CACHE}, &host.InspectReply{Cache: []*host.CacheEntry{
			{Source: "builtin", Name: "ubuntu", AllocatedBytes: 100, ExclusiveBytes: proto.Uint64(0), LastUsedUnix: 1234},
			{Source: "global", Name: "ruby", AllocatedBytes: 100},
		}}},
	} {
		ctx, client := connect(t, inspectionHost{query: test.query, reply: test.reply})
		reply, err := client.Inspect(ctx, test.query)
		if err != nil || !proto.Equal(reply, test.reply) {
			t.Fatalf("%s: got %v, %v; want %v", test.query.View, reply, err, test.reply)
		}
	}
}
