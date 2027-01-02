package workspace

import (
	"context"
	"path/filepath"
	"strings"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/reflect/protoreflect"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/image"
	"sbx/proto/host"
)

// Initial requests have only singular message fields and scalar lists.
func knownRequest(m protoreflect.Message) bool {
	valid := m.IsValid() && len(m.GetUnknown()) == 0
	m.Range(func(f protoreflect.FieldDescriptor, value protoreflect.Value) bool {
		if f.Message() != nil {
			valid = valid && knownRequest(value.Message())
		}
		return valid
	})
	return valid
}

func (s *service) Inspect(ctx context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	invalid := status.Error(codes.InvalidArgument, "invalid inspection request")
	if !knownRequest(q.ProtoReflect()) {
		return nil, invalid
	}
	if s.local != nil {
		return s.local.inspect(ctx, q)
	}
	switch q.View {
	case host.InspectRequest_WORKSPACES, host.InspectRequest_PROCESSES:
		return s.peers.Inspect(ctx, q)
	case host.InspectRequest_IMAGES:
		if q.Id != "" || q.Image != "" || !filepath.IsAbs(q.Workspace) {
			return nil, invalid
		}
		rows, err := listImages(ctx, s.home, s.peers.Store, q.Workspace)
		return &host.InspectReply{Images: rows}, err
	case host.InspectRequest_CACHE:
		if q.Id != "" || q.Image != "" || q.Workspace != "" {
			return nil, invalid
		}
		images, err := image.Open(filepath.Join(s.home, ".sbx"))
		if err != nil {
			return nil, failure(err, "Cannot open image storage. Check ~/.sbx permissions.")
		}
		entries, err := images.ListCache(ctx)
		if err != nil {
			return nil, failure(err, "Cache inventory incomplete. Check storage permissions and active operations.")
		}
		reply := &host.InspectReply{}
		for _, entry := range entries {
			reply.Cache = append(reply.Cache, cacheRow(entry))
		}
		return reply, nil
	default:
		return nil, invalid
	}
}

func (s *service) Change(stream host.Host_ChangeServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	change := frame.GetChange()
	id := change.GetOperationId()
	invalid := status.Error(codes.InvalidArgument, "invalid change request")
	if !knownRequest(frame.ProtoReflect()) || id == "" || len(id) > 256 || strings.ContainsRune(id, 0) {
		return invalid
	}
	if s.local != nil {
		return s.local.stop(change, stream)
	}
	switch {
	case change.GetStop() != nil:
		return s.peers.Stop(change, stream)
	case change.GetRevoke() != nil:
		return revokeTrust(s.home, s.peers.Store, change, stream)
	case change.GetBuild() != nil:
		return s.build(change.GetBuild(), stream)
	case change.GetRemove() != nil || change.GetPrune() != nil:
		return s.changeCache(change, stream)
	default:
		return invalid
	}
}

func (s *service) build(b *host.Build, stream host.Host_ChangeServer) error {
	r, err := resolveBuild(s.home, s.peers.Store, b, stream)
	if err != nil {
		return failure(err, "Build not approved or settings unavailable. Check project trust and the selected image.")
	}
	a, err := r.captureAuthority(s.home)
	if err != nil {
		return failure(err, "Cannot verify build inputs. Check the selected Containerfile and its files.")
	}
	if _, err := inspectInstallation(s.dir); err != nil {
		return failure(err, "Cannot verify the sbx installation. Check the installed files.")
	}
	pin, err := s.resolveImage(stream.Context(), a)
	if err != nil {
		return failure(err, "Could not confirm the build. Check sbx images, build inputs and access permissions.")
	}
	if err := pin.Close(); err != nil {
		return failure(err, "Image built but storage cleanup failed. Check sbx images.")
	}
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "Built " + pin.Reference + "."}})
}

func (s *service) resolveImage(ctx context.Context, a *authority) (*image.Pin, error) {
	if a.definition == nil {
		ref, err := image.Reference(a.request.plan.Image)
		if err != nil {
			return nil, err
		}
		images, err := image.Open(filepath.Join(s.home, ".sbx"))
		if err != nil {
			return nil, err
		}
		return images.Pin(ctx, ref)
	}
	b := builder.Builder{Home: s.home, SystemDir: filepath.Join(s.dir, "system")}
	req := builder.Request{Definition: a.definition, Explicit: a.request.launch == nil,
		DownloadCA: a.hostCAs, Recheck: a.recheck, Fence: a.fence}
	if l := a.request.launch; l != nil && (l.Terminal == nil || l.Command == host.Launch_EXEC || len(l.Args) != 0) {
		return b.Resolve(ctx, req)
	}
	return a.request.resolveWithProgress(ctx, req, b.Resolve)
}

func (r *request) resolveWithProgress(ctx context.Context, req builder.Request, resolve func(context.Context, builder.Request) (*image.Pin, error)) (*image.Pin, error) {
	// Reserve check, queue, recheck and five milestones each for the target,
	// builtin parent and Ubuntu so flow control cannot hold a lease.
	const milestones = 3 + 3*5
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	updates := make(chan *host.BuildProgress, milestones+1)
	sent := make(chan error, 1)
	go func() {
		for p := range updates {
			if err := r.sendBuildProgress(p); err != nil {
				cancel()
				sent <- err
				return
			}
		}
		sent <- nil
	}()
	req.Progress = func(p *host.BuildProgress) {
		// The builder reports serially. Allow at most one pending detail.
		if p.CompletedVertices != 0 && len(updates) != 0 {
			return
		}
		updates <- p
	}
	pin, err := resolve(ctx, req)
	close(updates)
	// Finish sending before any further conversation. On cancellation the
	// handler must return to unblock a stalled gRPC Send.
	var sendErr error
	select {
	case sendErr = <-sent:
	case <-ctx.Done():
		sendErr = ctx.Err()
	}
	if err != nil {
		return nil, err
	}
	if sendErr != nil {
		pin.Close()
		return nil, sendErr
	}
	return pin, nil
}

func (r *request) sendBuildProgress(p *host.BuildProgress) error {
	if r.launch == nil {
		return r.change.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_BuildProgress{BuildProgress: p}})
	}
	return r.execute.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_BuildProgress{BuildProgress: p}})
}
