package workspace

import (
	"context"
	"path/filepath"
	"regexp"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

var (
	workspacePrefix = regexp.MustCompile(`^[0-9a-f]{12,64}$`)
	imageFilter     = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
)

func (p Peers) Inspect(ctx context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	if q.GetView() != host.InspectRequest_WORKSPACES && q.GetView() != host.InspectRequest_PROCESSES || q.Workspace != "" ||
		q.Image != "" && (q.View != host.InspectRequest_PROCESSES || !imageFilter.MatchString(q.Image)) {
		return nil, status.Error(codes.InvalidArgument, "invalid workspace inspection request")
	}
	rows, err := p.records(ctx)
	if err != nil {
		return nil, err
	}
	if q.Id != "" {
		rows, err = byPrefix(rows, q.Id)
		if err != nil {
			return nil, err
		}
	}
	reply := &host.InspectReply{}
	for _, r := range rows {
		local, err := p.inspectOwner(ctx, r, q.View)
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		if local == nil && err == nil {
			continue
		}
		if err != nil || !validInventory(local, r.Workspace, q.View) {
			if q.View == host.InspectRequest_PROCESSES {
				return nil, status.Errorf(codes.FailedPrecondition, "cannot verify processes for workspace %s; check sbx ls", r.Workspace.ID)
			}
			reply.Workspaces = append(reply.Workspaces, &host.Workspace{Id: r.Workspace.ID, Path: r.Workspace.Path, Status: "recovery required"})
			continue
		}
		reply.Workspaces = append(reply.Workspaces, local.Workspaces...)
		for _, process := range local.Processes {
			if q.Image != "" && process.Image != q.Image {
				continue
			}
			if fields := strings.Fields(process.Command); len(fields) > 0 {
				process.Command = filepath.Base(fields[0])
			}
			reply.Processes = append(reply.Processes, process)
		}
	}
	return reply, nil
}

func (p Peers) inspectOwner(ctx context.Context, r state.Record, view host.InspectRequest_View) (*host.InspectReply, error) {
	conn, _, err := p.Connect(ctx, r)
	if err != nil {
		// Only a positively recovered run disappears from the inventory.
		return nil, p.recover(ctx, r)
	}
	defer conn.Close()
	ctx, cancel := context.WithTimeout(ctx, peerTimeout)
	defer cancel()
	return host.NewHostClient(conn).Inspect(ctx, &host.InspectRequest{View: view, Id: r.Workspace.ID})
}

func validInventory(reply *host.InspectReply, w state.Workspace, view host.InspectRequest_View) bool {
	if len(reply.Images) != 0 || len(reply.Cache) != 0 {
		return false
	}
	if view == host.InspectRequest_WORKSPACES {
		return len(reply.Processes) == 0 && len(reply.Workspaces) == 1 && reply.Workspaces[0].Id == w.ID &&
			reply.Workspaces[0].Path == w.Path && reply.Workspaces[0].Status != ""
	}
	for _, process := range reply.Processes {
		if process.WorkspaceId != w.ID || process.Id == "" {
			return false
		}
	}
	return len(reply.Workspaces) == 0
}

func (p Peers) records(ctx context.Context) ([]state.Record, error) {
	ctx, cancel := context.WithTimeout(ctx, peerTimeout)
	defer cancel()
	rows, err := p.Store.Records(ctx)
	if err != nil {
		return nil, status.Error(codes.FailedPrecondition, "workspace inventory incomplete; check ~/.sbx/state and ~/.sbx/runtime for recovery before retrying")
	}
	return rows, nil
}

func byPrefix(rows []state.Record, id string) ([]state.Record, error) {
	if !workspacePrefix.MatchString(id) {
		return nil, status.Error(codes.InvalidArgument, "use a workspace ID from sbx ls or at least 12 lowercase hexadecimal digits of it")
	}
	var match []state.Record
	for _, r := range rows {
		if strings.HasPrefix(r.Workspace.ID, id) {
			if match != nil {
				return nil, status.Error(codes.InvalidArgument, "ambiguous workspace ID; use the full ID from sbx ls")
			}
			match = []state.Record{r}
		}
	}
	if match == nil {
		return nil, status.Error(codes.NotFound, "workspace not found; check sbx ls")
	}
	return match, nil
}
