package workspace

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"time"

	"sbx/proto"
	"sbx/proto/host"
)

type serviceClient struct {
	host.HostClient
	ctx  context.Context
	done <-chan error
}

func startWorkspaceService(t *testing.T, h *requestHost, dir string) serviceClient {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 12*time.Second)
	t.Cleanup(cancel)
	r, w, err := os.Pipe()
	checkRequest(t, err)
	done := make(chan error, 1)
	go func() { done <- Serve(ctx, h.home, dir, h.owner.Path, w) }()
	path, id, msg := readStartup(t, r)
	if msg != "" || id.GetWorkspaceId() != h.owner.ID {
		t.Fatalf("workspace startup: %q %v", msg, id)
	}
	return serviceClient{connectEndpoint(t, path, id), ctx, done}
}

func (c serviceClient) launch(t *testing.T, l *host.Launch) host.Host_ExecuteClient {
	t.Helper()
	s, err := c.Execute(c.ctx)
	checkRequest(t, err)
	checkRequest(t, s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: l}}))
	return s
}

func (c serviceClient) stopped(t *testing.T, h *requestHost) {
	t.Helper()
	select {
	case err := <-c.done:
		checkRequest(t, err)
	case <-c.ctx.Done():
		t.Fatal("Host did not drain")
	}
	records, err := h.store.Records(c.ctx)
	checkRequest(t, err)
	if len(records) != 0 {
		t.Fatalf("stale workspace: %v", records)
	}
}

func TestServicePreflight(t *testing.T) {
	for _, tc := range []string{"overlap", "missing", "terminal"} {
		t.Run(tc, func(t *testing.T) {
			h := requestFixture(t)
			dir := installedFixture(t, h)
			l := h.launch()
			l.NoConfig = true
			switch tc {
			case "overlap":
				checkRequest(t, os.Rename(dir, h.owner.Path+"/install"))
				dir = h.owner.Path + "/install"
			case "missing":
				checkRequest(t, os.Remove(dir+"/system/kernel"))
			case "terminal":
				l.Terminal = &rpc.Window{Columns: 80, Rows: 20}
				l.Terminal.ProtoReflect().SetUnknown([]byte{0x18, 1})
			}
			c := startWorkspaceService(t, h, dir)
			if _, err := c.Inspect(c.ctx, &host.InspectRequest{View: host.InspectRequest_IMAGES, Workspace: h.owner.Path}); err == nil {
				t.Fatal("workspace handled management request")
			}
			_, err := c.launch(t, l).Recv()
			if err == nil || strings.Contains(err.Error(), h.home) {
				t.Fatalf("prompted or leaked on bad preflight: %v", err)
			}
			if tc == "missing" && !strings.Contains(err.Error(), "installed files") {
				t.Fatalf("missing system files reported as project selection failure: %v", err)
			}
			c.stopped(t, h)
			if _, err := os.Stat(h.owner.Path + "/.sbx"); !errors.Is(err, os.ErrNotExist) {
				t.Fatal("mutated project")
			}
		})
	}
}

func TestServiceStopPending(t *testing.T) {
	h := requestFixture(t)
	c := startWorkspaceService(t, h, installedFixture(t, h))
	bad, err := c.Execute(c.ctx)
	checkRequest(t, err)
	checkRequest(t, bad.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Environment{Environment: &host.EnvironmentValues{Values: map[string]string{"A": "B"}}}}))
	if _, err = bad.Recv(); err == nil {
		t.Fatal("accepted non-launch")
	}
	l := h.launch()
	l.NoConfig = true
	pending := c.launch(t, l)
	nextReview(t, pending, host.Prompt_PROJECT_TRUST)
	if _, err := c.launch(t, l).Recv(); err == nil {
		t.Fatal("duplicate operation admitted")
	}
	ctx, m := managementService(t, h)
	rows, err := m.Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: h.owner.ID[:12]})
	checkRequest(t, err)
	if len(rows.Workspaces) != 1 || rows.Workspaces[0].ProcessCount != 0 || rows.Workspaces[0].Status != "starting" {
		t.Fatal(rows)
	}
	_, m = managementService(t, h)
	stop := sendStop(t, m, "stop", &host.Stop{Workspace: h.owner.Path, Force: true})
	prompt := stopPrompt(t, stop)
	decideStop(t, stop, prompt.Id, host.Decision_APPROVE)
	checkStopCompletion(t, stop)
	if _, err = pending.Recv(); err == nil {
		t.Fatal("pending approval survived confirmed stop")
	}
	c.stopped(t, h)
}

func TestServiceGlobalLaunch(t *testing.T) {
	h := requestFixture(t)
	c := startWorkspaceService(t, h, installedFixture(t, h))
	l := h.launch()
	l.NoConfig = true
	l.Image = "not-built"
	s := c.launch(t, l)
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_TRUST)
	e, err := s.Recv()
	if err == nil || strings.Contains(err.Error(), h.home) {
		t.Fatalf("missing global: %v %v", e, err)
	}
	for _, detail := range []string{"~/.sbx/images/global/" + l.Image + "/Containerfile", "sbx build " + l.Image} {
		if !strings.Contains(err.Error(), detail) {
			t.Errorf("global recovery missing %q: %v", detail, err)
		}
	}
	c.stopped(t, h)
	if _, err := os.Stat(h.home + "/.sbx/state/locks/builder.lock"); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("missing global entered build queue")
	}
}
