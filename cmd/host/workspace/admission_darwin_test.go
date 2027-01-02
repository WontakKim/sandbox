package workspace

import (
	"context"
	"errors"
	"net"
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"sbx/cmd/host/network"
	"sbx/proto/host"
)

type admissionHost struct {
	*localWorkspace
	listener  net.Listener
	shutdowns atomic.Int32
}

func newAdmissionHost(t *testing.T, peers Peers) *admissionHost {
	t.Helper()
	w, err := peers.Store.Resolve(t.TempDir())
	checkPeer(t, err)
	owner, err := peers.Store.Start(t.Context(), w)
	checkPeer(t, err)
	listener, err := owner.Listen(t.Context(), host.Listen)
	checkPeer(t, err)
	h := &admissionHost{listener: listener}
	h.localWorkspace = newLocalWorkspace(peers.Store, owner, func() { h.shutdowns.Add(1) })
	t.Cleanup(func() {
		if err := listener.Close(); err != nil && !errors.Is(err, net.ErrClosed) {
			t.Error(err)
		}
		checkPeer(t, owner.Finish(context.Background(), nil))
	})
	return h
}

func TestAdmissionShutdown(t *testing.T) {
	for _, operations := range [][]string{nil, {"approval", "build"}} {
		h := newAdmissionHost(t, newPeers(t))
		var work []*admission
		for _, id := range operations {
			a, err := h.begin(t.Context(), id)
			checkPeer(t, err)
			work = append(work, a)
		}
		h.shutdown()
		if h.shutdowns.Load() != 1 {
			t.Fatal("shutdown waited for work to return")
		}
		if _, err := h.begin(t.Context(), "late"); err == nil {
			t.Fatal("admitted after shutdown")
		}
		for _, a := range work {
			if a.ctx.Err() == nil {
				t.Fatal("pending work not canceled")
			}
			a.finish()
		}
		h.shutdown()
		if h.shutdowns.Load() != 1 {
			t.Fatal("repeated shutdown")
		}
	}
}

func TestAdmissionOtherProcesses(t *testing.T) {
	h := newAdmissionHost(t, newPeers(t))
	h.running(network.Policy{})
	a, err := h.begin(t.Context(), "self")
	checkPeer(t, err)
	defer a.finish()
	a.started("ubuntu", "shell", false)
	peer, err := h.begin(t.Context(), "peer")
	checkPeer(t, err)
	defer peer.finish()
	if got := a.countOtherProcesses(); got != 0 {
		t.Fatalf("counted self or a pending launch: %d", got)
	}
	if got := peer.countOtherProcesses(); got != 0 {
		t.Fatalf("reported %d peers without a confirmed start", got)
	}
	peer.started("ubuntu", "server", false)
	if got := a.countOtherProcesses(); got != 1 {
		t.Fatalf("expected one listed peer, got %d", got)
	}
	h.shutdown()
	if got := a.countOtherProcesses(); got != 0 {
		t.Fatalf("reported %d peers during shutdown", got)
	}
}

func TestAdmissionOperation(t *testing.T) {
	h := newAdmissionHost(t, newPeers(t))
	peer, err := h.begin(t.Context(), "other")
	checkPeer(t, err)
	operation := "private-" + strings.Repeat("a", 248)
	first, err := h.begin(t.Context(), operation)
	checkPeer(t, err)
	for _, id := range []string{"", "private\x00id", operation + "x", operation} {
		if _, err := h.begin(t.Context(), id); err == nil || strings.Contains(err.Error(), "private") {
			t.Errorf("invalid or duplicate operation admitted or leaked: %v", err)
		}
	}
	first.finish()
	if _, err := h.begin(t.Context(), operation); err == nil || strings.Contains(err.Error(), "private") {
		t.Errorf("replayed or leaked a completed operation: %v", err)
	}
	if h.shutdowns.Load() != 0 || peer.ctx.Err() != nil {
		t.Fatal("rejection interrupted unrelated work")
	}
	peer.finish()
	if h.shutdowns.Load() != 1 {
		t.Fatal("rejected operation held the gate")
	}
}

func TestAdmissionAbandonedStartup(t *testing.T) {
	for _, id := range []string{"", "disconnected"} {
		h := newAdmissionHost(t, newPeers(t))
		ctx, cancel := context.WithCancel(t.Context())
		if id != "" {
			cancel()
		}
		_, err := h.begin(ctx, id)
		cancel()
		if err == nil || h.shutdowns.Load() != 1 {
			t.Errorf("first invalid or canceled launch stranded the Host: %v", err)
		}
	}
}

func TestAdmissionRaces(t *testing.T) {
	h := newAdmissionHost(t, newPeers(t))
	var group sync.WaitGroup
	var winners atomic.Int32
	var first *admission
	for range 16 {
		group.Go(func() {
			if a, err := h.begin(t.Context(), "same"); err == nil && winners.Add(1) == 1 {
				first = a
			}
		})
	}
	group.Wait()
	if winners.Load() != 1 {
		t.Fatal("concurrent operation did not have one winner")
	}
	group.Go(first.finish)
	second, err := h.begin(t.Context(), "race")
	group.Wait()
	if err == nil {
		if h.shutdowns.Load() != 0 || second.ctx.Err() != nil {
			t.Fatal("shutdown raced past the accepted launch")
		}
		group.Go(second.finish)
		group.Go(h.shutdown)
		group.Wait()
	}
	if h.shutdowns.Load() != 1 {
		t.Fatal("expected a single shutdown following last exit")
	}
}

func TestAdmissionPending(t *testing.T) {
	h := newAdmissionHost(t, newPeers(t))
	ctx, lost := context.WithCancel(t.Context())
	defer lost()
	first, err := h.begin(ctx, "first")
	checkPeer(t, err)
	pending, err := h.begin(t.Context(), "second")
	checkPeer(t, err)
	// Both Guest bootstrap.ValidID and the Host Guest client require this grammar.
	valid := regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)
	if first.id == pending.id || !valid.MatchString(first.id) || !valid.MatchString(pending.id) {
		t.Fatal("missing distinct Guest process identities")
	}
	lost()
	if first.ctx.Err() == nil || pending.ctx.Err() != nil {
		t.Fatal("caller loss did not cancel just its command")
	}
	first.finish()
	first.finish()
	if h.shutdowns.Load() != 0 || pending.ctx.Err() != nil {
		t.Fatal("shutdown under a pending launch")
	}
	pending.finish()
	if pending.ctx.Err() == nil || h.shutdowns.Load() != 1 {
		t.Fatal("last setup failure did not release and shut down")
	}
	if _, err := h.begin(t.Context(), "late"); err == nil {
		t.Fatal("admitted after last release")
	}
}
