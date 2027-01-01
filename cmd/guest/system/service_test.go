package system

import (
	"context"
	"errors"
	"io"
	"strings"
	"testing"
	"time"

	"sbx/cmd/guest/share"
	"sbx/proto"
	"sbx/proto/guest"
)

type fakeMachine struct {
	configured, prepared int
	startError           error
}

func (m *fakeMachine) configure(context.Context, *guest.Configure) error { m.configured++; return nil }

func (m *fakeMachine) prepare(context.Context, *guest.Prepare) error {
	m.prepared++
	return errors.New("failed to apply layer")
}

func (m *fakeMachine) mountImage(*guest.MountImage) error { return nil }

func (m *fakeMachine) create(*guest.CreateContainer, *share.Files) error { return nil }

func (m *fakeMachine) stop(string) error { return nil }

func (m *fakeMachine) listeners() ([]uint32, error) { return []uint32{1009, 3000, 9090}, nil }

func (m *fakeMachine) shutdown() error { return nil }

func (m *fakeMachine) execute(ctx context.Context, r *guest.Process, s guest.Guest_ExecuteServer) (*rpc.Exit, error) {
	if m.startError != nil {
		return nil, m.startError
	}
	if err := s.Send(&guest.ExecuteEvent{Frame: &guest.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: r.ProcessId}}}); err != nil {
		return nil, err
	}
	<-ctx.Done()
	return &rpc.Exit{Status: &rpc.Exit_Signal{Signal: 9}}, nil
}

func operation(id string) *guest.Operation {
	return &guest.Operation{Id: id, RunId: "run", BootId: "boot"}
}

func apply(t *testing.T, s *service, id string, m *guest.Mutation, success bool) {
	t.Helper()
	m.Operation = operation(id)
	got, err := s.Apply(t.Context(), m)
	if err != nil || success != (got.GetDone() != nil) || !success && got.GetFailure() == nil {
		t.Fatalf("operation %s: %v %v", id, got, err)
	}
}

func TestOneShotPreparation(t *testing.T) {
	m := &fakeMachine{}
	s := newService(guest.Mode_PREPARATION, m)
	cfg := &guest.Mutation{Action: &guest.Mutation_Configure{Configure: &guest.Configure{Disk: &guest.Disk{Kind: guest.Disk_NEW}}}}
	prep := &guest.Mutation{Action: &guest.Mutation_Prepare{Prepare: &guest.Prepare{
		Tag: "layers", ManifestDigest: "sha256:" + strings.Repeat("a", 64), Layers: []*guest.Layer{{}},
	}}}
	apply(t, s, "too-soon", prep, false)
	apply(t, s, "cfg", cfg, true)
	apply(t, s, "again", cfg, false)
	apply(t, s, "apply", prep, false)
	apply(t, s, "retry", prep, false)
	if m.configured != 1 || m.prepared != 1 {
		t.Fatalf("configure %d prepare %d", m.configured, m.prepared)
	}
	apply(t, s, "shutdown", &guest.Mutation{Action: &guest.Mutation_Shutdown{Shutdown: &rpc.Empty{}}}, true)
}

type session struct {
	guest.Guest_ExecuteServer
	ctx    context.Context
	p      *guest.Process
	events chan *guest.ExecuteEvent
}

func (s *session) Context() context.Context { return s.ctx }

func (s *session) Send(e *guest.ExecuteEvent) error { s.events <- e; return nil }

func (s *session) Recv() (*guest.ExecuteRequest, error) {
	if s.p == nil {
		return nil, io.EOF
	}
	r := &guest.ExecuteRequest{Frame: &guest.ExecuteRequest_Process{Process: s.p}}
	s.p = nil
	return r, nil
}

func TestConcurrentProcesses(t *testing.T) {
	m := &fakeMachine{}
	s := newService(guest.Mode_RUNTIME, m)
	apply(t, s, "cfg", &guest.Mutation{Action: &guest.Mutation_Configure{Configure: &guest.Configure{Network: &guest.Network{Forward: []uint32{3000}}}}}, true)
	digest := "sha256:" + strings.Repeat("b", 64)
	create := &guest.Mutation{Action: &guest.Mutation_CreateContainer{CreateContainer: &guest.CreateContainer{ContainerId: "container", ManifestDigest: digest}}}
	apply(t, s, "unapproved", create, false)
	apply(t, s, "mount", &guest.Mutation{Action: &guest.Mutation_MountImage{MountImage: &guest.MountImage{ManifestDigest: digest, Tag: "images"}}}, true)
	apply(t, s, "create", create, true)
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	launch := func(id string, ctx context.Context) chan *guest.ExecuteEvent {
		events := make(chan *guest.ExecuteEvent, 3)
		go func() {
			defer close(events)
			err := s.Execute(&session{ctx: ctx, p: &guest.Process{Operation: operation(id), ContainerId: "container", ProcessId: id, Args: []string{"cmd"}}, events: events})
			if err != nil {
				t.Error(err)
			}
		}()
		return events
	}
	m.startError = errors.New("start failed")
	if e := <-(launch("fail", ctx)); e.GetResult().GetFailure() == nil {
		t.Fatal(e)
	}
	m.startError = nil
	first, disconnect := context.WithCancel(ctx)
	defer disconnect()
	a, b := launch("a", first), launch("b", ctx)
	if (<-a).GetStarted() == nil || (<-b).GetStarted() == nil {
		t.Fatal("missing started")
	}
	disconnect()
	if e := <-a; e.GetResult().GetExit().GetSignal() != 9 {
		t.Fatal(e)
	}
	active, err := s.Inventory(ctx, &rpc.Empty{})
	if err != nil || len(active.Processes) != 1 || active.Processes[0].ProcessId != "b" ||
		len(active.ListeningForward) != 1 || active.ListeningForward[0] != 3000 {
		t.Fatal(active, err)
	}
	stop := &guest.Mutation{Action: &guest.Mutation_StopContainer{StopContainer: &guest.StopContainer{ContainerId: "container"}}}
	apply(t, s, "busy", stop, false)
	apply(t, s, "kill", &guest.Mutation{Action: &guest.Mutation_StopProcess{StopProcess: &guest.StopProcess{ProcessId: "b"}}}, true)
	if e := <-b; e.GetResult().GetExit().GetSignal() != 9 {
		t.Fatal(e)
	}
	apply(t, s, "retire", stop, true)
}

func TestNeverExposeImageTagAsGrant(t *testing.T) {
	s := newService(guest.Mode_RUNTIME, &fakeMachine{})
	apply(t, s, "configure", &guest.Mutation{Action: &guest.Mutation_Configure{Configure: &guest.Configure{}}}, true)
	digest := "sha256:" + strings.Repeat("c", 64)
	mount := func(tag, digest string) *guest.Mutation {
		return &guest.Mutation{Action: &guest.Mutation_MountImage{MountImage: &guest.MountImage{Tag: tag, ManifestDigest: digest}}}
	}
	create := func(tag string) *guest.Mutation {
		return &guest.Mutation{Action: &guest.Mutation_CreateContainer{CreateContainer: &guest.CreateContainer{
			ContainerId: "ct", ManifestDigest: digest,
			Mounts: []*guest.Mount{
				{Tag: "project", Kind: guest.Mount_PROJECT, Target: "/workspace", Writable: true},
				{Tag: tag, Kind: guest.Mount_DIRECTORY, Target: "/references"},
			},
		}}}
	}
	apply(t, s, "image", mount("images", digest), true)
	apply(t, s, "expose", create("images"), false)
	apply(t, s, "safe", create("grant"), true)
	apply(t, s, "collision", mount("grant", "sha256:"+strings.Repeat("a", 64)), false)
}
