package workspace

import (
	"context"
	"crypto/rand"
	"fmt"
	"maps"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/network"
	"sbx/proto/host"
)

// Publish the active VM's approved ports, never those of a pending launch.
func (l *localWorkspace) running(policy network.Policy) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.stopping {
		return
	}
	l.workspace.Status = "running"
	l.workspace.Forward = inventoryPorts(policy.Forward)
	l.workspace.Reverse = inventoryPorts(policy.Reverse)
}

func inventoryPorts(ports []uint16) []uint32 {
	result := make([]uint32, len(ports))
	for i, port := range ports {
		result[i] = uint32(port)
	}
	return result
}

func (l *localWorkspace) inspect(ctx context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if q.GetId() != l.workspace.Id || q.Workspace != "" || q.Image != "" ||
		q.View != host.InspectRequest_WORKSPACES && q.View != host.InspectRequest_PROCESSES {
		return nil, status.Error(codes.InvalidArgument, "invalid local inspection request")
	}
	if err := l.store.Verify(l.owner.Record()); err != nil {
		return nil, status.Error(codes.FailedPrecondition, "cannot verify workspace ownership; check sbx ls")
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	reply := &host.InspectReply{}
	if q.View == host.InspectRequest_WORKSPACES {
		row := proto.CloneOf(l.workspace)
		if l.stopping {
			row.Status = "stopping"
		}
		reply.Workspaces = []*host.Workspace{row}
	}
	for _, process := range l.launches {
		if process == nil {
			continue
		}
		if q.View == host.InspectRequest_WORKSPACES {
			reply.Workspaces[0].ProcessCount++
		} else {
			reply.Processes = append(reply.Processes, proto.CloneOf(process))
		}
	}
	return reply, nil
}

func (l *localWorkspace) stop(change *host.Change, stream host.Host_ChangeServer) error {
	target := change.GetStop()
	if target == nil || target.Id != l.workspace.Id || !target.Force || target.All || target.Workspace != "" {
		return status.Error(codes.InvalidArgument, "invalid local stop request")
	}
	record := l.owner.Record()
	if err := l.store.Verify(record); err != nil {
		return status.Error(codes.FailedPrecondition, "cannot verify workspace ownership; check sbx ls")
	}
	l.mu.Lock()
	if err := l.claimLocked(stream.Context(), change.OperationId); err != nil {
		l.mu.Unlock()
		return err
	}
	// A nil value is pending. Started replaces it with an immutable process,
	// so this snapshot also detects transitions and same-count replacements.
	reviewed := maps.Clone(l.launches)
	l.mu.Unlock()

	prompt := &host.Prompt{
		Id: rand.Text(), Kind: host.Prompt_CONFIRM,
		Text: fmt.Sprintf("Stop workspace %s? This ends all commands, cancels pending launches and permanently discards temporary files.", l.workspace.Id),
	}
	if err := stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
		return err
	}
	reply, err := stream.Recv()
	if err != nil || !prompt.IsValidReply(reply.GetDecision()) || reply.GetDecision().Choice != host.Decision_APPROVE {
		return status.Error(codes.Canceled, "stop cancelled")
	}

	l.mu.Lock()
	if l.stopping || !maps.Equal(reviewed, l.launches) || l.store.Verify(record) != nil || stream.Context().Err() != nil {
		l.mu.Unlock()
		return status.Error(codes.Aborted, "stop not confirmed; review sbx ls and sbx ps")
	}
	l.shutdownLocked()
	l.mu.Unlock()
	l.onShutdown()
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Stop request accepted."}})
}
