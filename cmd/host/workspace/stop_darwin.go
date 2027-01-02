package workspace

import (
	"context"
	"crypto/rand"
	"fmt"
	"path/filepath"
	"reflect"
	"strings"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

func (p Peers) stopTargets(ctx context.Context, stop *host.Stop) ([]state.Record, error) {
	id := stop.Id
	switch {
	case stop.All && id == "" && stop.Workspace == "":
		return p.records(ctx)
	case !stop.All && id == "" && filepath.IsAbs(stop.Workspace):
		w, err := p.Store.Resolve(stop.Workspace)
		if err != nil {
			return nil, status.Error(codes.InvalidArgument, "cannot verify the project directory; select a workspace ID from sbx ls")
		}
		id = w.ID
	case stop.All || id == "" || stop.Workspace != "":
		return nil, status.Error(codes.InvalidArgument, "specify one workspace ID, project directory or --all")
	}
	rows, err := p.records(ctx)
	if err != nil {
		return nil, err
	}
	return byPrefix(rows, id)
}

// Stop handles a one-shot management stream after its initial Change frame.
func (p Peers) Stop(change *host.Change, stream host.Host_ChangeServer) error {
	stop := change.GetStop()
	if stop == nil || change.OperationId == "" || len(change.OperationId) > 256 {
		return status.Error(codes.InvalidArgument, "invalid stop request")
	}
	ctx := stream.Context()
	rows, err := p.stopTargets(ctx, stop)
	if err != nil {
		return err
	}
	var pending []pendingStop
	var recovery []state.Record
	for _, r := range rows {
		conn, _, err := p.Connect(ctx, r)
		if err != nil {
			if p.Store.Verify(r) == nil {
				return status.Errorf(codes.FailedPrecondition, "cannot contact the verified owner of workspace %s; check sbx ls", r.Workspace.ID)
			}
			recovery = append(recovery, r)
			continue
		}
		defer conn.Close()
		if !stop.Force {
			return status.Errorf(codes.FailedPrecondition, "workspace %s is active; review sbx ps before using sbx stop --force %s", r.Workspace.ID, r.Workspace.ID)
		}
		request, err := prepareStop(ctx, conn, r, change.OperationId)
		if err != nil {
			return status.Errorf(codes.FailedPrecondition, "cannot verify stop readiness for workspace %s; check sbx ls", r.Workspace.ID)
		}
		pending = append(pending, request)
	}
	if stop.Force && len(rows) != 0 {
		if err := confirmStop(stream, pending, recovery); err != nil {
			return err
		}
	}
	changed := status.Error(codes.Aborted, "workspace selection or ownership changed; review sbx ls before trying again")
	current, err := p.stopTargets(ctx, stop)
	if err != nil || !reflect.DeepEqual(rows, current) {
		return changed
	}
	for _, request := range pending {
		if request.stream.Context().Err() != nil || p.Store.Verify(request.record) != nil {
			return changed
		}
	}
	for _, r := range recovery {
		if err := p.recover(ctx, r); err != nil {
			return status.Errorf(codes.FailedPrecondition, "workspace %s requires recovery; check sbx ls", r.Workspace.ID)
		}
	}
	var uncertain []string
	for i, request := range pending {
		if i > 0 || len(recovery) > 0 {
			if !p.sameBatch(ctx, rows) || p.Store.Verify(request.record) != nil {
				return status.Error(codes.Aborted, "workspaces changed during stop; some stops may have completed. Check sbx ls and sbx ps")
			}
		}
		if !request.approve() {
			uncertain = append(uncertain, request.record.Workspace.ID)
		}
	}
	if len(uncertain) > 0 {
		return status.Errorf(codes.Aborted, "stop not confirmed for %s; check sbx ls and sbx ps before trying again", strings.Join(uncertain, ", "))
	}
	message := fmt.Sprintf("Stop requests confirmed: %d. Workspaces recovered: %d.", len(pending), len(recovery))
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: message}})
}

// Already stopped owners can disappear, but --all never expands to new runs.
func (p Peers) sameBatch(ctx context.Context, rows []state.Record) bool {
	current, err := p.records(ctx)
	if err != nil {
		return false
	}
	runs := make(map[string]string, len(rows))
	for _, r := range rows {
		runs[r.Workspace.ID] = r.RunID
	}
	for _, r := range current {
		if runs[r.Workspace.ID] != r.RunID {
			return false
		}
	}
	return true
}

type pendingStop struct {
	record   state.Record
	conn     *grpc.ClientConn
	stream   host.Host_ChangeClient
	promptID string
}

func prepareStop(ctx context.Context, conn *grpc.ClientConn, r state.Record, operationID string) (pendingStop, error) {
	// Bound the peer exchange, not the user's time to review the decision.
	timer := time.AfterFunc(peerTimeout, func() { conn.Close() })
	defer timer.Stop()
	stream, err := host.NewHostClient(conn).Change(ctx)
	if err != nil {
		return pendingStop{}, err
	}
	stop := &host.Stop{Id: r.Workspace.ID, Force: true}
	change := &host.Change{OperationId: operationID, Action: &host.Change_Stop{Stop: stop}}
	if err := stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}); err != nil {
		return pendingStop{}, err
	}
	event, err := stream.Recv()
	if err != nil {
		return pendingStop{}, err
	}
	prompt := event.GetPrompt()
	if prompt.GetKind() != host.Prompt_CONFIRM || prompt.Id == "" {
		return pendingStop{}, status.Error(codes.FailedPrecondition, "invalid stop confirmation")
	}
	return pendingStop{r, conn, stream, prompt.Id}, nil
}

func confirmStop(stream host.Host_ChangeServer, pending []pendingStop, recovery []state.Record) error {
	var text strings.Builder
	for _, request := range pending {
		w := request.record.Workspace
		fmt.Fprintf(&text, "Stop %s  %q\n", w.ID, w.Path)
	}
	for _, r := range recovery {
		fmt.Fprintf(&text, "Attempt recovery only after verifying shutdown: %s  %q\n", r.Workspace.ID, r.Workspace.Path)
	}
	text.WriteString("Stopping ends all commands and descendants and cancels pending launches.\n" +
		"You will permanently discard temporary home directories and other unshared files. Unsaved work may be lost.\n" +
		"Changes to project files and other shared files on your Mac remain. Stop the selected workspaces?")
	prompt := &host.Prompt{Id: rand.Text(), Kind: host.Prompt_CONFIRM, Text: text.String()}
	if err := stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
		return err
	}
	reply, err := stream.Recv()
	if err != nil || !prompt.IsValidReply(reply.GetDecision()) || reply.GetDecision().Choice != host.Decision_APPROVE {
		return status.Error(codes.Canceled, "stop cancelled")
	}
	return nil
}

func (s pendingStop) approve() bool {
	timer := time.AfterFunc(30*time.Second, func() { s.conn.Close() })
	defer timer.Stop()
	d := &host.Decision{PromptId: s.promptID, Choice: host.Decision_APPROVE}
	if err := s.stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: d}}); err != nil {
		return false
	}
	event, err := s.stream.Recv()
	_, completed := event.GetFrame().(*host.ChangeEvent_Completed)
	return err == nil && completed
}
