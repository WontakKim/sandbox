package workspace

import (
	"context"
	"fmt"
	"io"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/cmd/host/network"
	"sbx/proto/host"
)

func requireLocalStopError(t *testing.T, stream host.Host_ChangeClient) {
	t.Helper()
	event, err := stream.Recv()
	if err == nil || err == io.EOF || status.Code(err) == codes.DeadlineExceeded || status.Code(err) == codes.Unavailable ||
		strings.Contains(err.Error(), "private") {
		t.Errorf("expected safe stop rejection without a timeout, got %v, %v", event, err)
	}
}

func TestLocalStopScope(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	r := h.owner.Record()
	id := r.Workspace.ID
	target := &host.Stop{Id: id, Force: true}
	a, err := h.begin(t.Context(), "private-operation")
	checkPeer(t, err)
	defer a.finish()
	for _, frame := range []*host.ChangeRequest{
		{Frame: &host.ChangeRequest_Decision{Decision: &host.Decision{Choice: host.Decision_APPROVE}}},
		{Frame: &host.ChangeRequest_Change{Change: &host.Change{OperationId: "other", Action: &host.Change_Build{Build: &host.Build{}}}}},
	} {
		ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
		stream, err := client.Change(ctx)
		checkPeer(t, err)
		checkPeer(t, stream.Send(frame))
		requireLocalStopError(t, stream)
		cancel()
	}
	for i, stop := range []*host.Stop{
		{Id: id}, {Id: id[:12], Force: true}, {Id: strings.Repeat("a", 64), Force: true},
		{All: true, Force: true}, {Id: id, All: true, Force: true}, {Id: id, Workspace: r.Workspace.Path, Force: true},
	} {
		requireLocalStopError(t, sendStop(t, client, fmt.Sprint(i), stop))
	}
	for _, op := range []string{"", "private\x00stop", strings.Repeat("a", 257), "private-operation"} {
		requireLocalStopError(t, sendStop(t, client, op, target))
	}
	checkPeer(t, os.Chmod(r.Socket, 0400))
	defer func() { checkPeer(t, os.Chmod(r.Socket, 0600)) }()
	requireLocalStopError(t, sendStop(t, client, "unverified", target))
	if h.shutdowns.Load() != 0 || a.ctx.Err() != nil {
		t.Fatal("invalid control request affected pending launch")
	}
}

func TestLocalStopWithoutConsent(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	target := &host.Stop{Id: h.owner.Record().Workspace.ID, Force: true}
	a, err := h.begin(t.Context(), "private-launch")
	checkPeer(t, err)
	defer a.finish()
	var previous string
	for _, op := range []string{"cancel", "wrong correlation", "trust", "another change", "disconnect"} {
		stream := sendStop(t, client, op, target)
		prompt := stopPrompt(t, stream)
		if prompt.Id == previous || !strings.Contains(prompt.Text, target.Id) || strings.Contains(prompt.Text, "private") {
			t.Fatalf("invalid local prompt: %v", prompt)
		}
		switch op {
		case "cancel":
			decideStop(t, stream, prompt.Id, host.Decision_CANCEL)
		case "wrong correlation":
			decideStop(t, stream, previous, host.Decision_APPROVE)
		case "trust":
			decideStop(t, stream, prompt.Id, host.Decision_TRUST)
		case "another change":
			change := &host.Change{OperationId: "extra", Action: &host.Change_Stop{Stop: target}}
			checkPeer(t, stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
		case "disconnect":
			checkPeer(t, stream.CloseSend())
		}
		requireLocalStopError(t, stream)
		previous = prompt.Id
	}
	requireLocalStopError(t, sendStop(t, client, "disconnect", target))
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	batch, err := managementClient(t, peers).Change(ctx)
	checkPeer(t, err)
	change := &host.Change{OperationId: "lost-batch", Action: &host.Change_Stop{Stop: target}}
	checkPeer(t, batch.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
	stopPrompt(t, batch)
	cancel()
	if _, err := batch.Recv(); status.Code(err) != codes.Canceled {
		t.Fatalf("expected CLI cancellation, got %v", err)
	}
	requireLocalStopError(t, sendStop(t, client, change.OperationId, target))
	if _, err := h.begin(t.Context(), "cancel"); err == nil || h.shutdowns.Load() != 0 || a.ctx.Err() != nil {
		t.Fatal("operation replay or unapproved stop")
	}
}

func TestLocalStopDrift(t *testing.T) {
	for _, change := range []string{"pending replacement", "active replacement", "started", "ownership"} {
		t.Run(change, func(t *testing.T) {
			peers := newPeers(t)
			h := newAdmissionHost(t, peers)
			client := serveLocalControl(t, peers, h)
			r := h.owner.Record()
			peer, err := h.begin(t.Context(), "peer")
			checkPeer(t, err)
			defer peer.finish()
			h.running(network.Policy{Default: "deny"})
			peer.started("ubuntu", "bash", false)
			other, err := h.begin(t.Context(), "other")
			checkPeer(t, err)
			if change == "active replacement" {
				other.started("ruby", "ruby", false)
			}
			stream := sendStop(t, client, "review", &host.Stop{Id: r.Workspace.ID, Force: true})
			prompt := stopPrompt(t, stream)
			switch change {
			case "pending replacement", "active replacement":
				other.finish()
				other, err = h.begin(t.Context(), "replacement")
				checkPeer(t, err)
				if change == "active replacement" {
					other.started("ruby", "ruby", false)
				}
			case "started":
				other.started("ruby", "ruby", false)
			case "ownership":
				checkPeer(t, os.Chmod(r.Socket, 0400))
				defer func() { checkPeer(t, os.Chmod(r.Socket, 0600)) }()
			}
			defer other.finish()
			decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
			requireLocalStopError(t, stream)
			if h.shutdowns.Load() != 0 || peer.ctx.Err() != nil || other.ctx.Err() != nil {
				t.Fatal("stale approval canceled current work")
			}
		})
	}
}

func TestLocalConcurrentStops(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	target := &host.Stop{Id: h.owner.Record().Workspace.ID, Force: true}
	a, err := h.begin(t.Context(), "work")
	checkPeer(t, err)
	defer a.finish()
	h.running(network.Policy{Default: "allow"})
	first, second := sendStop(t, client, "first", target), sendStop(t, client, "second", target)
	one, two := stopPrompt(t, first), stopPrompt(t, second)
	decideStop(t, first, one.Id, host.Decision_APPROVE)
	decideStop(t, second, two.Id, host.Decision_APPROVE)
	accepted := 0
	for _, stream := range []host.Host_ChangeClient{first, second} {
		event, err := stream.Recv()
		if err == nil {
			if _, ok := event.GetFrame().(*host.ChangeEvent_Completed); !ok {
				t.Fatalf("unexpected event: %v", event)
			}
			accepted++
		} else if status.Code(err) == codes.DeadlineExceeded {
			t.Fatal(err)
		}
	}
	requireLocalStopError(t, sendStop(t, client, "late", target))
	a.started("ruby", "late", false)
	h.running(network.Policy{Default: "deny", Reverse: []uint16{8000}})
	ls, err := client.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: target.Id})
	if err == nil && (len(ls.Workspaces) != 1 || ls.Workspaces[0].Status == "running" ||
		ls.Workspaces[0].ProcessCount != 0 || len(ls.Workspaces[0].Reverse) != 0) {
		t.Errorf("republished after stop: %v", ls)
	}
	if accepted != 1 || h.shutdowns.Load() != 1 || a.ctx.Err() == nil {
		t.Errorf("concurrent stops: accepted %d, shutdowns %d", accepted, h.shutdowns.Load())
	}
}

func TestLocalBlockedConsent(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	w := h.owner.Record().Workspace
	active, err := h.begin(t.Context(), "active")
	checkPeer(t, err)
	defer active.finish()
	h.running(network.Policy{Default: "deny"})
	active.started("ubuntu", "bash", false)
	ctx, cancel := context.WithTimeout(t.Context(), 20*time.Second)
	defer cancel()
	for _, op := range []string{"lost", "stalled"} {
		call, err := client.Execute(ctx)
		checkPeer(t, err)
		launch := &host.Launch{OperationId: op, Workspace: w.Path, Command: host.Launch_RUN}
		checkPeer(t, call.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: launch}}))
		nextReview(t, call, host.Prompt_PROJECT_TRUST, w.Path)
		if op == "stalled" {
			stop := sendStop(t, managementClient(t, peers), "interrupt", &host.Stop{Id: w.ID, Force: true})
			prompt := stopPrompt(t, stop)
			decideStop(t, stop, prompt.Id, host.Decision_APPROVE)
			checkStopCompletion(t, stop)
			if h.shutdowns.Load() != 1 || active.ctx.Err() == nil || call.Context().Err() != nil {
				t.Fatal("shutdown did not signal while trust RPC still awaited input")
			}
		}
		checkPeer(t, call.CloseSend())
		if _, err := call.Recv(); err == nil || ctx.Err() != nil {
			t.Fatalf("expected unapproved launch to fail: %v", err)
		}
		if op == "lost" && (active.ctx.Err() != nil || h.shutdowns.Load() != 0) {
			t.Fatal("loss during consent interrupted a healthy command")
		}
	}
}

func TestLocalStopAdmissionRace(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	pending, err := h.begin(t.Context(), "original")
	checkPeer(t, err)
	defer pending.finish()
	stream := sendStop(t, client, "race", &host.Stop{Id: h.owner.Record().Workspace.ID, Force: true})
	prompt := stopPrompt(t, stream)
	var group sync.WaitGroup
	var joining *admission
	var joinErr error
	group.Go(func() { joining, joinErr = h.begin(t.Context(), "joining") })
	decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
	event, err := stream.Recv()
	group.Wait()
	if joinErr == nil {
		defer joining.finish()
		if err == nil || status.Code(err) == codes.DeadlineExceeded || h.shutdowns.Load() != 0 || pending.ctx.Err() != nil || joining.ctx.Err() != nil {
			t.Fatalf("stop overtook accepted launch: %v, %v", event, err)
		}
	} else if _, ok := event.GetFrame().(*host.ChangeEvent_Completed); !ok || err != nil || h.shutdowns.Load() != 1 || pending.ctx.Err() == nil {
		t.Fatalf("launch rejected without a confirmed stop: %v, %v", event, err)
	}
}

func TestLocalStopBatch(t *testing.T) {
	peers := newPeers(t)
	active, starting := newAdmissionHost(t, peers), newAdmissionHost(t, peers)
	serveLocalControl(t, peers, active)
	serveLocalControl(t, peers, starting)
	command, err := active.begin(t.Context(), "command")
	checkPeer(t, err)
	active.running(network.Policy{Default: "deny"})
	command.started("ubuntu", "bash", false)
	pending, err := starting.begin(t.Context(), "build")
	checkPeer(t, err)
	stream := sendStop(t, managementClient(t, peers), "batch", &host.Stop{All: true, Force: true})
	prompt := stopPrompt(t, stream)
	for _, h := range []*admissionHost{active, starting} {
		if !strings.Contains(prompt.Text, h.owner.Record().Workspace.ID) || h.shutdowns.Load() != 0 {
			t.Fatalf("expected one combined confirmation before shutdown: %v", prompt)
		}
	}
	if pending.ctx.Err() != nil || command.ctx.Err() != nil {
		t.Fatal("canceled before approval")
	}
	decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
	checkStopCompletion(t, stream)
	if pending.ctx.Err() == nil || command.ctx.Err() == nil {
		t.Fatal("approved shutdown did not cancel pending and started commands")
	}
	for _, h := range []*admissionHost{active, starting} {
		if _, err := h.begin(t.Context(), "late"); err == nil || h.shutdowns.Load() != 1 {
			t.Fatal("stop did not fence and signal before pending work returned")
		}
		checkPeer(t, peers.Store.Verify(h.owner.Record()))
	}
	command.finish()
	pending.finish()
	if active.shutdowns.Load() != 1 || starting.shutdowns.Load() != 1 {
		t.Fatal("duplicate shutdown on last finish")
	}
}
