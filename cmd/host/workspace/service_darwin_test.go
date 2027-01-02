package workspace

import (
	"context"
	"errors"
	"os"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"sbx/cmd/host/image"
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

func TestWorkspaceProgressFailure(t *testing.T) {
	h := requestFixture(t)
	s := service{home: h.home, peers: Peers{Store: h.store}}
	auth := launchAuthority(t, h)
	var events []*host.ExecuteEvent
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		job := command{admission: &admission{ctx: ctx, cancel: cancel}, authority: auth}
		auth.request.execute = commandStream{ctx: ctx, onEvent: func(e *host.ExecuteEvent) { events = append(events, e) }}
		terminal := &rpc.Window{Rows: 20, Columns: 80}
		for _, tc := range []struct {
			command      host.Launch_Command
			terminal     *rpc.Window
			args         []string
			wantProgress bool
		}{
			{host.Launch_RUN, nil, nil, false},
			{host.Launch_RUN, terminal, nil, true},
			{host.Launch_RUN, terminal, []string{"--resume"}, true},
			{host.Launch_SHELL, terminal, nil, true},
			{host.Launch_SHELL, terminal, []string{"-c", "pwd"}, false},
			{host.Launch_EXEC, terminal, []string{"pwd"}, false},
		} {
			events = nil
			l := auth.request.launch
			l.Command, l.Terminal, l.Args = tc.command, tc.terminal, tc.args
			time.Sleep(7 * time.Second) // Work before setup must not count toward the filesystem clock.
			if err := s.mount(&job, &image.Pin{}); err == nil {
				t.Fatal("accepted an invalid pin")
			}
			if !tc.wantProgress {
				if len(events) != 0 {
					t.Fatalf("unexpected progress for %v %q: %v", tc.command, tc.args, events)
				}
				continue
			}
			if len(events) != 1 || events[0].GetWorkspaceProgress().GetPhase() != host.WorkspaceProgress_FILESYSTEM || events[0].GetWorkspaceProgress().ElapsedNanos != 0 {
				t.Fatalf("expected only filesystem setup for %v %q before preparation failed: %v", tc.command, tc.args, events)
			}
		}
	})
}

func TestWorkspaceProgressBlocked(t *testing.T) {
	h := requestFixture(t)
	s := service{home: h.home, peers: Peers{Store: h.store}}
	auth := launchAuthority(t, h)
	auth.request.launch.Terminal = &rpc.Window{Rows: 20, Columns: 80}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	job := command{admission: &admission{ctx: ctx, cancel: cancel}, authority: auth}
	sending, release := make(chan struct{}), make(chan struct{})
	defer close(release)
	auth.request.execute = commandStream{ctx: t.Context(), onEvent: func(*host.ExecuteEvent) {
		close(sending)
		<-release
	}}
	done := make(chan error, 1)
	go func() { done <- s.mount(&job, &image.Pin{}) }()
	select {
	case <-sending:
		cancel()
	case <-time.After(3 * time.Second):
		t.Fatal("no startup update")
	}
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("lost startup failure")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("blocked progress trapped canceled setup")
	}
}

func TestWorkspaceProgressStartup(t *testing.T) {
	for _, tc := range []struct {
		filesystem host.WorkspaceProgress_Phase
		bootDelay  time.Duration
	}{{host.WorkspaceProgress_PREPARED, 5 * time.Second}, {host.WorkspaceProgress_REUSED, 2 * time.Second}} {
		synctest.Test(t, func(t *testing.T) {
			var s service
			prepared := &image.Prepared{Reused: tc.filesystem == host.WorkspaceProgress_REUSED}
			var events []host.WorkspaceProgress_Phase
			var starting time.Time
			report := func(phase host.WorkspaceProgress_Phase) {
				events = append(events, phase)
				if phase == host.WorkspaceProgress_STARTING {
					starting = time.Now()
				}
			}
			boots := 0
			boot := func() error {
				boots++
				if len(events) != 2 || events[0] != tc.filesystem || events[1] != host.WorkspaceProgress_STARTING {
					t.Errorf("expected filesystem outcome and start before boot, got %v", events)
				}
				time.Sleep(tc.bootDelay)
				return nil
			}
			phase, err := s.startWorkspace(prepared, boot, report)
			checkRequest(t, err)
			if phase != host.WorkspaceProgress_STARTED || time.Since(starting) < tc.bootDelay || len(events) != 2 {
				t.Fatalf("fresh boot reported %v after %v: %v", phase, time.Since(starting), events)
			}
			events = nil
			phase, err = s.startWorkspace(prepared, boot, report)
			checkRequest(t, err)
			if boots != 1 || phase != host.WorkspaceProgress_JOINED || len(events) != 1 || events[0] != tc.filesystem {
				t.Fatalf("new mount on running workspace: boots %d, %v, %v", boots, phase, events)
			}
		})
	}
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
