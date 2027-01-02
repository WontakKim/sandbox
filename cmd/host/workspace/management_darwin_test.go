package workspace

import (
	"context"
	"os"
	"strings"
	"testing"
	"time"

	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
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
