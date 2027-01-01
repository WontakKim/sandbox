package workspace

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"sbx/cmd/host/state"
	"sbx/proto"
	"sbx/proto/host"
)

type managementPeer struct {
	host.UnimplementedHostServer
	peers Peers
}

func (p managementPeer) Change(stream host.Host_ChangeServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	return p.peers.Stop(frame.GetChange(), stream)
}

func managementClient(t *testing.T, peers Peers) host.HostClient {
	t.Helper()
	dir, err := os.MkdirTemp("/private/tmp", "sbx-peer-")
	checkPeer(t, err)
	path := filepath.Join(dir, "host.sock")
	listener, err := host.Listen(path)
	checkPeer(t, err)
	server, err := host.NewServer("", "manager", managementPeer{peers: peers})
	checkPeer(t, err)
	go server.Serve(listener)
	t.Cleanup(func() {
		server.Stop()
		checkPeer(t, os.Remove(path))
		checkPeer(t, os.Remove(dir))
	})
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	conn, err := host.Connect(ctx, path, &host.Identity{Version: rpc.Version, RunId: "manager", Pid: int64(os.Getpid())})
	checkPeer(t, err)
	t.Cleanup(func() { conn.Close() })
	return host.NewHostClient(conn)
}

func sendStop(t *testing.T, client host.HostClient, op string, stop *host.Stop) host.Host_ChangeClient {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	t.Cleanup(cancel)
	stream, err := client.Change(ctx)
	checkPeer(t, err)
	change := &host.Change{OperationId: op, Action: &host.Change_Stop{Stop: stop}}
	checkPeer(t, stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Change{Change: change}}))
	return stream
}

func checkStopCompletion(t *testing.T, stream host.Host_ChangeClient) {
	t.Helper()
	event, err := stream.Recv()
	checkPeer(t, err)
	if _, ok := event.Frame.(*host.ChangeEvent_Completed); !ok {
		t.Fatalf("expected completion, got %v", event)
	}
}

type stopOwner struct {
	host.UnimplementedHostServer
	promptID string
	fault    string
	onStop   func() error
	calls    atomic.Int32
	change   atomic.Pointer[host.Change]
	approved atomic.Int32
}

func (o *stopOwner) Change(stream host.Host_ChangeServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	o.calls.Add(1)
	o.change.Store(frame.GetChange())
	prompt := &host.Prompt{Kind: host.Prompt_CONFIRM, Id: o.promptID, Text: "owner-local confirmation"}
	switch o.fault {
	case "silent":
		<-stream.Context().Done()
		return stream.Context().Err()
	case "trust":
		prompt.Kind = host.Prompt_PROJECT_TRUST
	}
	if err := stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: prompt}}); err != nil {
		return err
	}
	frame, err = stream.Recv()
	if err != nil {
		return err
	}
	d := frame.GetDecision()
	if !prompt.IsValidReply(d) || d.Choice != host.Decision_APPROVE {
		return errors.New("invalid approval")
	}
	o.approved.Add(1)
	if o.fault == "lost" {
		return errors.New("secret diagnostic")
	}
	if o.onStop != nil {
		if err := o.onStop(); err != nil {
			return err
		}
	}
	return stream.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Completed{Completed: "owner done"}})
}

func stopPrompt(t *testing.T, stream host.Host_ChangeClient) *host.Prompt {
	t.Helper()
	event, err := stream.Recv()
	checkPeer(t, err)
	prompt := event.GetPrompt()
	if prompt.GetKind() != host.Prompt_CONFIRM || prompt.Id == "" {
		t.Fatalf("expected a correlated confirmation, got %v", event)
	}
	return prompt
}

func decideStop(t *testing.T, stream host.Host_ChangeClient, id string, choice host.Decision_Choice) {
	t.Helper()
	d := &host.Decision{PromptId: id, Choice: choice}
	checkPeer(t, stream.Send(&host.ChangeRequest{Frame: &host.ChangeRequest_Decision{Decision: d}}))
}

func TestStopConfirmation(t *testing.T) {
	for _, selector := range []string{"path", "prefix", "all"} {
		t.Run(selector, func(t *testing.T) {
			peers := newPeers(t)
			a, b := &stopOwner{promptID: "peer-a"}, &stopOwner{promptID: "peer-b"}
			first := servePeer(t, peers, t.TempDir(), a, "")
			second := servePeer(t, peers, t.TempDir(), b, "")
			targets := map[*stopOwner]testPeer{a: first}
			stop := &host.Stop{Force: true}
			switch selector {
			case "path":
				stop.Workspace = first.Workspace.Path
			case "prefix":
				stop.Id = first.Workspace.ID[:12]
			case "all":
				stop.All = true
				targets[b] = second
			}
			stream := sendStop(t, managementClient(t, peers), "request", stop)
			prompt := stopPrompt(t, stream)
			for _, detail := range []string{"stop", "descendants", "unsaved", "discard", "project", "mac"} {
				if !strings.Contains(strings.ToLower(prompt.Text), detail) {
					t.Errorf("missing %q warning: %q", detail, prompt.Text)
				}
			}
			for owner, peer := range targets {
				change := owner.change.Load()
				target := change.GetStop()
				if change.GetOperationId() != "request" || target.GetId() != peer.Workspace.ID || !target.Force || target.All || target.Workspace != "" || owner.approved.Load() != 0 {
					t.Fatalf("expected scoped, unapproved request for %s: %v", peer.Workspace.ID, change)
				}
				if prompt.Id == owner.promptID || !strings.Contains(prompt.Text, peer.Workspace.ID) || !strings.Contains(prompt.Text, peer.Workspace.Path) {
					t.Errorf("missing verified target or leaked peer correlation: %v", prompt)
				}
			}
			decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
			checkStopCompletion(t, stream)
			for owner := range targets {
				if owner.calls.Load() != 1 || owner.approved.Load() != 1 {
					t.Errorf("%s: requests %d, approvals %d", owner.promptID, owner.calls.Load(), owner.approved.Load())
				}
			}
			if !stop.All && (b.calls.Load() != 0 || strings.Contains(prompt.Text, second.Workspace.ID)) {
				t.Error("included unrelated workspace")
			}
		})
	}
}

func TestStopScheduled(t *testing.T) {
	peers := newPeers(t)
	path := filepath.Join(t.TempDir(), "project\nStop another?")
	checkPeer(t, os.Mkdir(path, 0700))
	peer := servePeer(t, peers, path, &stopOwner{promptID: "scheduled"}, "")
	stream := sendStop(t, managementClient(t, peers), "schedule", &host.Stop{Workspace: path, Force: true})
	prompt := stopPrompt(t, stream)
	if strings.Contains(prompt.Text, "\nStop another?") || !strings.Contains(prompt.Text, "another?") || !strings.Contains(prompt.Text, "home") {
		t.Errorf("unsafe project name or missing temporary home warning: %v", prompt)
	}
	decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
	event, err := stream.Recv()
	checkPeer(t, err)
	checkPeer(t, peers.Store.Verify(peer.Record))
	if _, ok := event.GetFrame().(*host.ChangeEvent_Completed); !ok || strings.HasPrefix(event.GetCompleted(), "Stopped ") {
		t.Errorf("expected acknowledgement of the request, not a claim of completed shutdown: %v", event)
	}
}

func TestStopWithoutApproval(t *testing.T) {
	peers := newPeers(t)
	owner := &stopOwner{promptID: "local"}
	servePeer(t, peers, t.TempDir(), owner, "")
	client := managementClient(t, peers)
	var previous string
	for _, choice := range []host.Decision_Choice{host.Decision_CANCEL, host.Decision_TRUST, host.Decision_APPROVE, host.Decision_CHOICE_UNSPECIFIED} {
		stream := sendStop(t, client, choice.String(), &host.Stop{All: true, Force: true})
		prompt := stopPrompt(t, stream)
		switch choice {
		case host.Decision_APPROVE:
			decideStop(t, stream, previous, choice)
		case host.Decision_CHOICE_UNSPECIFIED:
			checkPeer(t, stream.CloseSend())
		default:
			decideStop(t, stream, prompt.Id, choice)
		}
		previous = prompt.Id
		if event, err := stream.Recv(); err == nil || owner.approved.Load() != 0 {
			t.Errorf("accepted %s without correlated approval: %v, %v", choice, event, err)
		}
	}
}

func TestStopPreflight(t *testing.T) {
	for _, fault := range []string{"trust", "silent"} {
		t.Run(fault, func(t *testing.T) {
			peers := newPeers(t)
			good := &stopOwner{promptID: "other"}
			bad := &stopOwner{promptID: "bad", fault: fault}
			servePeer(t, peers, t.TempDir(), good, "")
			peer := servePeer(t, peers, t.TempDir(), bad, "")
			stream := sendStop(t, managementClient(t, peers), "preflight", &host.Stop{All: true, Force: true})
			_, err := stream.Recv()
			if err == nil || !strings.Contains(err.Error(), peer.Workspace.ID) || bad.calls.Load() != 1 || bad.approved.Load() != 0 || good.approved.Load() != 0 {
				t.Fatalf("expected preflight failure for %s without effects: %v", peer.Workspace.ID, err)
			}
		})
	}
}

func TestStopSelectionChanged(t *testing.T) {
	for _, change := range []string{"project", "run", "new workspace", "incomplete state"} {
		t.Run(change, func(t *testing.T) {
			peers := newPeers(t)
			owner, other := &stopOwner{promptID: "original"}, &stopOwner{promptID: "other"}
			peer := servePeer(t, peers, t.TempDir(), owner, "")
			stop := &host.Stop{All: true, Force: true}
			if change == "project" {
				stop = &host.Stop{Workspace: peer.Workspace.Path, Force: true}
			}
			stream := sendStop(t, managementClient(t, peers), "drift", stop)
			prompt := stopPrompt(t, stream)
			switch change {
			case "project":
				path := peer.Workspace.Path
				checkPeer(t, os.Rename(path, path+"-old"))
				checkPeer(t, os.Mkdir(path, 0700))
			case "run":
				peer.finish()
				servePeer(t, peers, peer.Workspace.Path, other, "")
			case "new workspace":
				servePeer(t, peers, t.TempDir(), other, "")
			case "incomplete state":
				checkPeer(t, os.Mkdir(filepath.Join(os.Getenv("HOME"), ".sbx/runtime/orphan"), 0700))
			}
			decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
			_, err := stream.Recv()
			if err == nil || !strings.Contains(err.Error(), "changed") || owner.approved.Load() != 0 || other.calls.Load() != 0 {
				t.Fatalf("followed stale consent: %v, approvals %d, replacement calls %d", err, owner.approved.Load(), other.calls.Load())
			}
		})
	}
}

func TestStopUnverifiedIdentity(t *testing.T) {
	peers := newPeers(t)
	owner := &stopOwner{promptID: "bad"}
	bad := servePeer(t, peers, t.TempDir(), owner, "run")
	_, err := sendStop(t, managementClient(t, peers), "identity", &host.Stop{All: true, Force: true}).Recv()
	if err == nil || !strings.Contains(err.Error(), bad.Workspace.ID) || owner.calls.Load() != 0 {
		t.Errorf("offered to stop an unverified Host: %v", err)
	}
	checkPeer(t, peers.Store.Verify(bad.Record))
}

func TestStopBatch(t *testing.T) {
	for _, fault := range []string{"new workspace", "lost result"} {
		t.Run(fault, func(t *testing.T) {
			peers := newPeers(t)
			first := make(chan struct{})
			resume := make(chan struct{})
			var attempts atomic.Int32
			onStop := func() error {
				if attempts.Add(1) == 1 {
					close(first)
					select {
					case <-resume:
					case <-t.Context().Done():
						return t.Context().Err()
					}
					if fault == "lost result" {
						return errors.New("stop reply lost")
					}
				}
				return nil
			}
			a := &stopOwner{promptID: "a", onStop: onStop}
			b := &stopOwner{promptID: "b", onStop: onStop}
			one := servePeer(t, peers, t.TempDir(), a, "")
			two := servePeer(t, peers, t.TempDir(), b, "")
			stream := sendStop(t, managementClient(t, peers), "batch", &host.Stop{All: true, Force: true})
			prompt := stopPrompt(t, stream)
			decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
			select {
			case <-first:
			case <-stream.Context().Done():
				t.Fatal("neither owner received approval")
			}
			initial := one.Workspace.ID
			if b.approved.Load() != 0 {
				initial = two.Workspace.ID
			}
			arrival := &stopOwner{promptID: "new"}
			if fault == "new workspace" {
				servePeer(t, peers, t.TempDir(), arrival, "")
			}
			close(resume)
			_, err := stream.Recv()
			if fault == "new workspace" {
				if err == nil || !strings.Contains(err.Error(), "changed") || attempts.Load() != 1 || arrival.calls.Load() != 0 {
					t.Errorf("continued after workspace set changed: %v, attempts %d", err, attempts.Load())
				}
			} else if err == nil || !strings.Contains(err.Error(), initial) || a.approved.Load() != 1 || b.approved.Load() != 1 {
				t.Errorf("expected independent stop and explicit failure for %s: %v, approvals %d and %d", initial, err, a.approved.Load(), b.approved.Load())
			}
		})
	}
}

func TestStopMixedNoProof(t *testing.T) {
	peers := newPeers(t)
	exited := leaveExitedOwner(t, peers)
	owner := &stopOwner{promptID: "live"}
	servePeer(t, peers, t.TempDir(), owner, "")
	peers.Detached = func(state.Record) error { return errors.New("disk still attached") }
	stream := sendStop(t, managementClient(t, peers), "unverified", &host.Stop{All: true, Force: true})
	prompt := stopPrompt(t, stream)
	decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
	if _, err := stream.Recv(); err == nil || !strings.Contains(err.Error(), exited.Workspace.ID) || owner.approved.Load() != 0 {
		t.Fatalf("approval crossed failed recovery: %v, approvals %d", err, owner.approved.Load())
	}
	checkPeer(t, exited.Disk.Check())
}

func TestStopMixedConsent(t *testing.T) {
	peers := newPeers(t)
	exited := leaveExitedOwner(t, peers)
	owner := &stopOwner{promptID: "live"}
	servePeer(t, peers, t.TempDir(), owner, "")
	peers.Detached = func(state.Record) error { return nil }
	client := managementClient(t, peers)
	for _, choice := range []host.Decision_Choice{host.Decision_CANCEL, host.Decision_APPROVE} {
		stream := sendStop(t, client, choice.String(), &host.Stop{All: true, Force: true})
		prompt := stopPrompt(t, stream)
		if !strings.Contains(prompt.Text, exited.Workspace.ID) || !strings.Contains(prompt.Text, "recover") {
			t.Errorf("missing recovery warning: %v", prompt)
		}
		checkPeer(t, exited.Disk.Check())
		decideStop(t, stream, prompt.Id, choice)
		if choice == host.Decision_CANCEL {
			if _, err := stream.Recv(); err == nil || owner.approved.Load() != 0 {
				t.Fatalf("cancelled batch approved: %v", err)
			}
			checkPeer(t, exited.Disk.Check())
			continue
		}
		checkStopCompletion(t, stream)
		if _, err := os.Stat(exited.Disk.Path); !errors.Is(err, os.ErrNotExist) || owner.approved.Load() != 1 {
			t.Fatalf("approved batch incomplete: %v", err)
		}
	}
}

func TestStopLostResult(t *testing.T) {
	peers := newPeers(t)
	owner := &stopOwner{promptID: "only", fault: "lost"}
	peer := servePeer(t, peers, t.TempDir(), owner, "")
	stream := sendStop(t, managementClient(t, peers), "lost", &host.Stop{Id: peer.Workspace.ID, Force: true})
	prompt := stopPrompt(t, stream)
	decideStop(t, stream, prompt.Id, host.Decision_APPROVE)
	_, err := stream.Recv()
	if err == nil || !strings.Contains(err.Error(), peer.Workspace.ID) || !strings.Contains(err.Error(), "not confirmed") || strings.Contains(err.Error(), "secret") {
		t.Errorf("incorrect stop outcome: %v", err)
	}
	if owner.calls.Load() != 1 || owner.approved.Load() != 1 {
		t.Errorf("requests %d, approvals %d", owner.calls.Load(), owner.approved.Load())
	}
	checkPeer(t, peers.Store.Verify(peer.Record))
}

func TestStopRecovery(t *testing.T) {
	peers := newPeers(t)
	r := leaveExitedOwner(t, peers)
	live := servePeer(t, peers, t.TempDir(), host.UnimplementedHostServer{}, "")
	byID := &host.Stop{Id: r.Workspace.ID}
	if _, err := sendStop(t, managementClient(t, peers), "no-proof", byID).Recv(); err == nil || !strings.Contains(err.Error(), "recovery") {
		t.Fatalf("no detachment proof: %v", err)
	}
	checkPeer(t, r.Disk.Check())
	peers.Detached = func(state.Record) error { return nil }
	client := managementClient(t, peers)
	if _, err := sendStop(t, client, "mixed", &host.Stop{All: true}).Recv(); err == nil {
		t.Fatal("--all ignored an active owner")
	}
	checkPeer(t, r.Disk.Check())
	checkStopCompletion(t, sendStop(t, client, "recover", byID))
	if _, err := os.Stat(r.Disk.Path); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("detached disk remains", err)
	}
	checkPeer(t, peers.Store.Verify(live.Record))
}

func TestStopTargets(t *testing.T) {
	peers := newPeers(t)
	client := managementClient(t, peers)
	checkStopCompletion(t, sendStop(t, client, "empty", &host.Stop{All: true}))
	live := servePeer(t, peers, t.TempDir(), host.UnimplementedHostServer{}, "")
	id, path := live.Workspace.ID, live.Workspace.Path
	alias := filepath.Join(t.TempDir(), "alias")
	checkPeer(t, os.Symlink(path, alias))
	for _, stop := range []*host.Stop{{All: true}, {Id: id[:12]}, {Workspace: alias}} {
		_, err := sendStop(t, client, "active", stop).Recv()
		if err == nil || !strings.Contains(err.Error(), id) || !strings.Contains(err.Error(), "--force") || !strings.Contains(err.Error(), "sbx ps") {
			t.Errorf("active stop %v: %v", stop, err)
		}
	}
	for _, stop := range []*host.Stop{
		{}, {Workspace: "."}, {All: true, Id: id}, {All: true, Workspace: alias}, {Id: id, Workspace: alias},
		{Id: id[:11]}, {Id: strings.Repeat("0", 64)}, {Workspace: t.TempDir()},
	} {
		if _, err := sendStop(t, client, "invalid", stop).Recv(); err == nil || strings.Contains(err.Error(), "--force") {
			t.Errorf("invalid target %v selected a peer: %v", stop, err)
		}
	}
	if _, err := sendStop(t, client, "", &host.Stop{All: true}).Recv(); err == nil || strings.Contains(err.Error(), "--force") {
		t.Errorf("empty operation ID: %v", err)
	}
	checkPeer(t, peers.Store.Verify(live.Record))
}
