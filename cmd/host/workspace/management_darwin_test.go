package workspace

import (
	"context"
	"os"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto"
	"sbx/proto/host"
)

func TestCacheConfirmation(t *testing.T) {
	h := requestFixture(t)
	entries := []image.CacheEntry{{Reference: "global/current"}, {Reference: "builtin/pi", Incomplete: true}}
	for _, choice := range []host.Decision_Choice{host.Decision_CANCEL, host.Decision_APPROVE} {
		s := &revokeStream{ctx: t.Context(), decide: func(p *host.Prompt) *host.Decision { return &host.Decision{PromptId: p.Id, Choice: choice} }}
		err := confirmCache(s, entries, true)
		if (err == nil) != (choice == host.Decision_APPROVE) {
			t.Fatal(err)
		}
		requireReview(t, s.prompt, host.Prompt_CONFIRM, "global/current", "builtin/pi", "1 incomplete", "unpack", "running")
	}
	link := h.home + "/project"
	checkRequest(t, os.Symlink(h.owner.Path, link))
	request := &host.RemoveCache{Workspace: link, Image: "."}
	ref, recheck, err := cacheTarget(h.store, request)
	checkRequest(t, err)
	if ref != "workspace/"+h.owner.ID {
		t.Fatal(ref)
	}
	checkRequest(t, recheck())
	checkRequest(t, os.Remove(link))
	checkRequest(t, os.Symlink(otherProject(t, h).owner.Path, link))
	if recheck() == nil {
		t.Fatal("project was replaced")
	}
	request.Image = "current"
	ref, _, err = cacheTarget(h.store, request)
	checkRequest(t, err)
	if ref != "global/current" {
		t.Fatal(ref)
	}
}

// A fresh verified management endpoint serves exactly one request, without boot files.
func managementService(t *testing.T, h *requestHost) (context.Context, host.HostClient) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
	peers := Peers{Store: h.store, Detached: vm.Detached}
	path, id, done := startEndpoint(t, ctx, Startup{Home: h.home, Peers: peers, Handler: func(o *state.Owner) host.HostServer {
		return &service{home: h.home, peers: peers}
	}})
	t.Cleanup(func() { cancel(); checkRequest(t, awaitEndpoint(t, done).err) })
	return ctx, connectEndpoint(t, path, id)
}

func managementChange(t *testing.T, h *requestHost, change *host.Change) host.Host_ChangeClient {
	t.Helper()
	ctx, c := managementService(t, h)
	s, err := c.Change(ctx)
	checkRequest(t, err)
	checkRequest(t, s.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
	return s
}

func TestManagementWithoutBoot(t *testing.T) {
	h := requestFixture(t)
	for _, view := range []host.InspectRequest_View{host.InspectRequest_WORKSPACES, host.InspectRequest_PROCESSES, host.InspectRequest_IMAGES, host.InspectRequest_CACHE} {
		ctx, c := managementService(t, h)
		q := &host.InspectRequest{View: view}
		if view == host.InspectRequest_IMAGES {
			q.Workspace = h.owner.Path
		}
		rows, err := c.Inspect(ctx, q)
		checkRequest(t, err)
		if view == host.InspectRequest_IMAGES {
			imageRow(t, rows.Images, "builtin", "ubuntu")
		}
	}
	ctx, c := managementService(t, h)
	if _, err := c.Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_CACHE, Id: h.owner.ID}); err == nil {
		t.Fatal("unexpected selector ignored")
	}
	for _, name := range []string{".", "ubuntu"} {
		s := managementChange(t, h, &host.Change{OperationId: "op", Action: &host.Change_Remove{Remove: &host.RemoveCache{Workspace: h.owner.Path, Image: name}}})
		e, err := s.Recv()
		checkRequest(t, err)
		if e.GetCompleted() == "" {
			t.Fatal("empty removal not completed")
		}
	}
	for _, all := range []bool{false, true} {
		s := managementChange(t, h, &host.Change{OperationId: "prune", Action: &host.Change_Prune{Prune: &host.PruneCache{All: all}}})
		e, err := s.Recv()
		checkRequest(t, err)
		requireReview(t, e.GetPrompt(), host.Prompt_CONFIRM, "interrupted")
		buildDecision(t, s, e.GetPrompt().Id, host.Decision_APPROVE)
		e, err = s.Recv()
		checkRequest(t, err)
		if e.GetCompleted() == "" {
			t.Fatal(e)
		}
	}
	a := launchAuthority(t, h)
	s := managementChange(t, h, revokeChange(h.owner.Path))
	e, err := s.Recv()
	checkRequest(t, err)
	buildDecision(t, s, e.GetPrompt().Id, host.Decision_APPROVE)
	e, err = s.Recv()
	checkRequest(t, err)
	if e.GetCompleted() == "" || a.recheck(t.Context()) == nil {
		t.Fatal("trust not revoked")
	}
}

func TestBuildProgress(t *testing.T) {
	for _, operation := range []string{"build", "run", "run with args"} {
		t.Run(operation, func(t *testing.T) {
			h := requestFixture(t)
			dir := installedFixture(t, h)
			lock, err := storage.TryLock(h.home + "/.sbx/state/locks/builder.lock")
			checkRequest(t, err)
			t.Cleanup(func() { checkRequest(t, lock.Close()) })
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			if operation == "build" {
				checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
				putRequestFile(t, h.owner.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest\n")
				peers := Peers{Store: h.store, Detached: vm.Detached}
				path, id, done := startEndpoint(t, ctx, Startup{Home: h.home, Peers: peers, Handler: func(*state.Owner) host.HostServer {
					return &service{home: h.home, dir: dir, peers: peers}
				}})
				t.Cleanup(func() { awaitEndpoint(t, done) })
				s, err := connectEndpoint(t, path, id).Change(ctx)
				checkRequest(t, err)
				b := &host.Build{Workspace: h.owner.Path, NoConfig: true}
				change := &host.Change{OperationId: "build", Action: &host.Change_Build{Build: b}}
				checkRequest(t, s.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
				e, err := s.Recv()
				checkRequest(t, err)
				requireReview(t, e.GetPrompt(), host.Prompt_PROJECT_TRUST, h.owner.Path)
				buildDecision(t, s, e.GetPrompt().Id, host.Decision_TRUST)
				e, err = s.Recv()
				checkRequest(t, err)
				if e.GetBuildProgress().GetPhase() != host.BuildProgress_QUEUE {
					t.Fatalf("while queued: %v", e)
				}
				return
			}
			c := startWorkspaceService(t, h, dir)
			l := h.launch()
			l.Image, l.NoConfig, l.Terminal = "ubuntu", true, &rpc.Window{Rows: 24, Columns: 80}
			if operation == "run with args" {
				l.Args = []string{"--resume"}
			}
			s, err := c.Execute(ctx)
			checkRequest(t, err)
			checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: l}}))
			launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
			for _, phase := range []host.BuildProgress_Phase{host.BuildProgress_CHECK, host.BuildProgress_QUEUE} {
				e, err := s.Recv()
				checkRequest(t, err)
				if e.GetBuildProgress().GetPhase() != phase {
					t.Fatalf("want %v, got %v", phase, e)
				}
			}
			cancel()
			c.stopped(t, h)
		})
	}
}

type stalledBuildStream struct {
	host.Host_ChangeServer
	started, resume chan struct{}
}

func (s *stalledBuildStream) Send(*host.ChangeEvent) error {
	close(s.started)
	<-s.resume
	return context.Canceled
}

func TestBuildProgressBlocked(t *testing.T) {
	h := requestFixture(t)
	s := &stalledBuildStream{started: make(chan struct{}), resume: make(chan struct{})}
	defer close(s.resume)
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	lock, err := storage.TryLock(h.home + "/.sbx/state/locks/builder.lock")
	checkRequest(t, err)
	defer lock.Close()
	r, err := resolveBuild(h.home, h.store, &host.Build{Image: "ubuntu", NoConfig: true}, s)
	checkRequest(t, err)
	a, err := r.captureAuthority(h.home)
	checkRequest(t, err)
	done := make(chan error, 1)
	go func() {
		_, err := (&service{home: h.home}).resolveImage(ctx, a)
		done <- err
	}()
	select {
	case <-s.started:
		cancel()
	case <-ctx.Done():
		t.Fatal("no queue update")
	}
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("lost cancellation")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("a blocked Send trapped the canceled build")
	}
}

type buildProgressStream struct {
	host.Host_ChangeServer
	send func(*host.BuildProgress) error
}

func (s buildProgressStream) Send(event *host.ChangeEvent) error {
	return s.send(event.GetBuildProgress())
}

func TestBuildProgressBurst(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var milestones []host.BuildProgress_Phase
		var details int
		resume := make(chan struct{})
		stream := buildProgressStream{send: func(p *host.BuildProgress) error {
			if p.CompletedVertices == 0 {
				milestones = append(milestones, p.Phase)
				return nil
			}
			if len(milestones) != 1 || milestones[0] != host.BuildProgress_SOLVE {
				t.Errorf("detail outside its solve: %v after %v", p, milestones)
			}
			details++
			if details == 1 {
				select {
				case <-resume:
				case <-time.After(time.Second):
					t.Error("blocked Send held the builder")
				}
			}
			return nil
		}}
		r := &request{change: stream}
		// A parent solve may be followed by another parent and the target.
		want := []host.BuildProgress_Phase{host.BuildProgress_SOLVE, host.BuildProgress_VERIFY, host.BuildProgress_PUBLISH, host.BuildProgress_BUILT}
		for range 2 {
			want = append(want, host.BuildProgress_INPUTS, host.BuildProgress_SOLVE, host.BuildProgress_VERIFY, host.BuildProgress_PUBLISH, host.BuildProgress_BUILT)
		}
		_, err := r.resolveWithProgress(t.Context(), builder.Request{}, func(_ context.Context, req builder.Request) (*image.Pin, error) {
			req.Progress(&host.BuildProgress{Phase: want[0], Parent: true})
			synctest.Wait()
			for i := uint32(1); i <= 1000; i++ {
				req.Progress(&host.BuildProgress{Phase: host.BuildProgress_SOLVE, Parent: true, CompletedVertices: i})
				if i == 1 {
					synctest.Wait()
				}
			}
			for _, phase := range want[1:] {
				req.Progress(&host.BuildProgress{Phase: phase})
			}
			close(resume)
			return &image.Pin{}, nil
		})
		checkRequest(t, err)
		if details < 1 || details > 2 || !slices.Equal(milestones, want) {
			t.Fatalf("expected one in-flight update, at most one pending and all milestones: %d, %v", details, milestones)
		}
	})
}

func TestBuildProgressLostDuringSolve(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		stream := buildProgressStream{send: func(p *host.BuildProgress) error {
			if p.CompletedVertices > 0 {
				return context.Canceled
			}
			return nil
		}}
		r := &request{change: stream}
		_, err := r.resolveWithProgress(t.Context(), builder.Request{}, func(ctx context.Context, req builder.Request) (*image.Pin, error) {
			req.Progress(&host.BuildProgress{Phase: host.BuildProgress_SOLVE})
			synctest.Wait()
			req.Progress(&host.BuildProgress{Phase: host.BuildProgress_SOLVE, CompletedVertices: 1})
			select {
			case <-ctx.Done():
			case <-time.After(time.Second):
				t.Fatal("solve still active after losing the progress stream")
			}
			return nil, ctx.Err()
		})
		if err != context.Canceled {
			t.Fatalf("expected cancellation on stream failure, got %v", err)
		}
	})
}

func TestManagementBuildScope(t *testing.T) {
	h := requestFixture(t)
	for _, id := range []string{"", strings.Repeat("Z", 257), "ok"} {
		b := &host.Build{Workspace: h.owner.Path, NoConfig: true}
		s := managementChange(t, h, &host.Change{OperationId: id, Action: &host.Change_Build{Build: b}})
		e, err := s.Recv()
		if id != "ok" {
			if err == nil {
				t.Fatal("prompted for invalid operation")
			}
			continue
		}
		checkRequest(t, err)
		requireReview(t, e.GetPrompt(), host.Prompt_PROJECT_TRUST, h.owner.Path)
		buildDecision(t, s, e.GetPrompt().Id, host.Decision_CANCEL)
		if _, err = s.Recv(); err == nil {
			t.Fatal("decline ignored")
		}
	}
	b := &host.Build{Workspace: h.owner.Path, Image: "missing", NoConfig: true}
	s := managementChange(t, h, &host.Change{OperationId: "ok", Action: &host.Change_Build{Build: b}})
	if e, err := s.Recv(); err == nil || strings.Contains(err.Error(), h.home) || strings.Contains(err.Error(), h.owner.Path) {
		t.Fatalf("named build prompted or leaked: %v %v", e, err)
	}
}
