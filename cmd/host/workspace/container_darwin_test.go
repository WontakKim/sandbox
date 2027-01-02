package workspace

import (
	"context"
	"errors"
	"net"
	"os"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/opencontainers/go-digest"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/config"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto"
	wire "sbx/proto/guest"
	"sbx/proto/host"
)

const containerImage digest.Digest = "sha256:1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef"

type containerGuest struct {
	wire.UnimplementedGuestServer
	store       *state.Store
	mu          sync.Mutex
	calls       []*wire.Mutation
	acks        int
	offers      chan *containerOffer
	stallFiles  bool
	onOffer     func()
	onInventory func()
	ids         []string
	reject      bool
	loseReply   bool
	onAck       func() error
}

func (g *containerGuest) Inventory(ctx context.Context, _ *rpc.Empty) (*wire.InventoryReply, error) {
	if _, ok := ctx.Deadline(); !ok {
		return nil, errors.New("unbounded inventory")
	}
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.onInventory != nil {
		g.onInventory()
	}
	return &wire.InventoryReply{ContainerIds: slices.Clone(g.ids)}, nil
}

func (g *containerGuest) Apply(ctx context.Context, m *wire.Mutation) (*wire.Result, error) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.calls = append(g.calls, m)
	if _, ok := ctx.Deadline(); !ok {
		return nil, errors.New("unbounded mutation")
	}
	if _, err := g.store.Result(m.Operation.RunId, m.Operation.Id); !errors.Is(err, state.ErrUnknown) {
		return nil, errors.New("missing pending operation")
	}
	if g.reject {
		g.reject = false
		return &wire.Result{Operation: m.Operation, Outcome: &wire.Result_Failure{Failure: &wire.Failure{}}}, nil
	}
	if req := m.GetCreateContainer(); req != nil {
		g.ids = append(g.ids, req.ContainerId)
	}
	if req := m.GetStopContainer(); req != nil {
		g.ids = slices.DeleteFunc(g.ids, func(id string) bool { return id == req.ContainerId })
	}
	if g.loseReply {
		g.loseReply = false
		return nil, errors.New("lost reply")
	}
	return &wire.Result{Operation: m.Operation, Outcome: &wire.Result_Done{Done: &rpc.Empty{}}}, nil
}

func (g *containerGuest) Acknowledge(_ context.Context, op *wire.Operation) (*rpc.Empty, error) {
	data, err := g.store.Result(op.RunId, op.Id)
	var saved wire.Result
	if err != nil || proto.Unmarshal(data, &saved) != nil || saved.Outcome == nil {
		return nil, errors.New("missing recorded outcome")
	}
	g.mu.Lock()
	g.acks++
	onAck := g.onAck
	g.onAck = nil
	g.mu.Unlock()
	if onAck != nil {
		return &rpc.Empty{}, onAck()
	}
	return &rpc.Empty{}, nil
}

type containerFixture struct {
	*requestHost
	ownerState *state.Owner
	runtime    *containers
	peer       *containerGuest
	identity   *wire.Identity
}

func (f *containerFixture) revoke(t *testing.T) {
	t.Helper()
	p := config.Project{Home: f.home, Path: f.owner.Path, WorkspaceID: f.owner.ID, Identity: config.Identity(f.owner.Directory)}
	checkRequest(t, p.Revoke())
}

func TestContainerAuthority(t *testing.T) {
	for _, tc := range []string{"digest", "owner", "boot", "canceled", "revoked", "project"} {
		t.Run(tc, func(t *testing.T) {
			f := newContainerFixture(t)
			r := f.approved(t, f.launch(), nil)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			manifest := containerImage
			switch tc {
			case "digest":
				manifest = "sha256:bad"
			case "owner":
				other := newContainerFixture(t)
				r = other.approved(t, other.launch(), nil)
			case "boot":
				f.identity.BootId = "other"
			case "canceled":
				cancel()
			case "revoked":
				f.revoke(t)
			case "project":
				checkRequest(t, os.Remove(f.owner.Path+"/.sbx"))
			}
			f.runtime.share = func(state.Record, string, bool) (string, string, error) {
				t.Error("exposed a directory before validation")
				return "rw", "bad", nil
			}
			if lease, err := f.runtime.acquire(ctx, r.request, r.access, manifest, nil); err == nil || lease != nil {
				t.Error("accepted invalid launch")
			}
			f.peer.mu.Lock()
			defer f.peer.mu.Unlock()
			if len(f.peer.calls) != 0 {
				t.Error("mutated guest")
			}
		})
	}
}

func newContainerFixture(t *testing.T) *containerFixture {
	t.Helper()
	h := processFixture(t)
	h.selected.Env = append(h.selected.Env, "GIT_CONFIG_SYSTEM=/image/git")
	ctx := t.Context()
	owner, err := h.store.Start(ctx, h.owner)
	checkRequest(t, err)
	t.Cleanup(func() { checkRequest(t, owner.Close()) })
	_, err = owner.CreateDisk(ctx, 1<<20, 1<<20)
	checkRequest(t, err)
	checkRequest(t, owner.SetBootID(ctx, "test-boot"))
	record := owner.Record()
	peer := &containerGuest{store: h.store}
	s, err := wire.NewServer(wire.Mode_RUNTIME, record.RunID, record.BootID, peer)
	checkRequest(t, err)
	listener := bufconn.Listen(65536)
	go s.Serve(listener)
	t.Cleanup(s.Stop)
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return listener.DialContext(ctx) })
	checkRequest(t, err)
	t.Cleanup(func() { conn.Close() })
	raw := wire.NewGuestClient(conn)
	id, err := wire.Verify(ctx, raw, wire.Mode_RUNTIME, record.RunID, record.BootID)
	checkRequest(t, err)
	client, err := guest.New(h.store, raw, id)
	checkRequest(t, err)
	runtime := newContainers(owner, client, &vm.Machine{Client: raw, Identity: id})
	runtime.share = func(r state.Record, path string, writable bool) (string, string, error) {
		if r.BootID != record.BootID || r.RunID != record.RunID || path != h.owner.Path || !writable {
			return "", "", errors.New("unexpected VM grant")
		}
		return "rw", "project", nil
	}
	return &containerFixture{h, owner, runtime, peer, id}
}

func (f *containerFixture) approved(t *testing.T, l *host.Launch, values map[string]string) *requestResult {
	t.Helper()
	s := f.execute(t, l)
	for {
		event, err := s.Recv()
		if err != nil {
			return f.resolved(t, err)
		}
		switch {
		case event.GetPrompt() != nil:
			p := event.GetPrompt()
			choice := host.Decision_APPROVE
			if p.Kind == host.Prompt_PROJECT_TRUST {
				choice = host.Decision_TRUST
			}
			launchDecision(t, s, p.Id, choice)
		case event.GetEnvironment() != nil:
			sendValues(t, s, values)
		default:
			t.Fatal("unexpected approval frame")
		}
	}
}

func (f *containerFixture) acquire(t *testing.T, r *requestResult, manifest digest.Digest, ca []byte) *containerLease {
	t.Helper()
	lease, err := f.runtime.acquire(t.Context(), r.request, r.access, manifest, ca)
	checkRequest(t, err)
	return lease
}

func (g *containerGuest) checkCalls(t *testing.T, creates int, stops ...string) {
	t.Helper()
	g.mu.Lock()
	defer g.mu.Unlock()
	for _, m := range g.calls {
		switch {
		case m.GetCreateContainer() != nil:
			creates--
		case len(stops) > 0 && m.GetStopContainer().GetContainerId() == stops[0]:
			stops = stops[1:]
		default:
			t.Fatalf("unexpected mutation %T or stop target %q", m.Action, m.GetStopContainer().GetContainerId())
		}
	}
	if creates != 0 || len(stops) > 0 {
		t.Fatalf("missing %d creates and %d stops", creates, len(stops))
	}
}

func TestContainerShare(t *testing.T) {
	f := newContainerFixture(t)
	putRequestFile(t, f.home+"/.sbx/config.yaml", "env: [MODE]")
	const count = 4
	var leases [count]*containerLease
	var errs [count]error
	var wg sync.WaitGroup
	start := make(chan struct{})
	for i, command := range []string{"git", "echo", "sh", "env"} {
		l := f.launch()
		l.Command = host.Launch_EXEC
		l.Args = []string{command}
		l.OperationId = command
		r := f.approved(t, l, map[string]string{"MODE": command})
		wg.Go(func() {
			<-start
			leases[i], errs[i] = f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil)
		})
	}
	close(start)
	wg.Wait()
	for i, err := range errs {
		checkRequest(t, err)
		if leases[i].id != leases[0].id {
			t.Fatal("compatible commands did not share")
		}
	}
	for i := range count - 1 {
		wg.Go(func() { errs[i] = leases[i].release() })
	}
	wg.Wait()
	for _, err := range errs {
		checkRequest(t, err)
	}
	checkRequest(t, leases[0].release())
	f.peer.checkCalls(t, 1)
	checkRequest(t, leases[count-1].release())
	f.peer.checkCalls(t, 1, leases[0].id)
	fresh := f.acquire(t, f.approved(t, f.launch(), map[string]string{"MODE": "other"}), containerImage, nil)
	if fresh.id == leases[0].id {
		t.Fatal("reused a removed container")
	}
	checkRequest(t, fresh.release())
	f.peer.checkCalls(t, 2, leases[0].id, fresh.id)
}

func TestContainerIsolation(t *testing.T) {
	f := newContainerFixture(t)
	isolated := f.launch()
	isolated.Isolated = true
	first := f.acquire(t, f.approved(t, isolated, nil), containerImage, nil)
	shared := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	second := f.acquire(t, f.approved(t, isolated, nil), containerImage, nil)
	other := f.acquire(t, f.approved(t, f.launch(), nil), digest.FromString("other"), nil)
	join := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	ids := map[string]bool{first.id: true, second.id: true, shared.id: true, other.id: true}
	if len(ids) != 4 || join.id != shared.id {
		t.Fatal("incorrect sharing across isolation or digest boundary")
	}
	checkRequest(t, shared.release())
	checkRequest(t, other.release())
	checkRequest(t, first.release())
	checkRequest(t, second.release())
	f.peer.checkCalls(t, 4, other.id, first.id, second.id)
	checkRequest(t, join.release())
	f.peer.checkCalls(t, 4, other.id, first.id, second.id, shared.id)
}

func TestContainerProcessSettingsChange(t *testing.T) {
	f := newContainerFixture(t)
	settings := f.home + "/.sbx/config.yaml"
	putRequestFile(t, settings, "env: [MODE=one]")
	a := f.approved(t, f.launch(), nil)
	first := f.acquire(t, a, containerImage, nil)
	putRequestFile(t, settings, "env: [MODE=two]")
	b := f.approved(t, f.launch(), nil)
	checkRequest(t, b.access.Recheck())
	if a.process.Environment["MODE"] != "one" || b.process.Environment["MODE"] != "two" {
		t.Fatal("expected distinct process environments")
	}
	second := f.acquire(t, b, containerImage, nil)
	if first.id != second.id {
		t.Errorf("process-only settings edit forked the container; original approval recheck: %v", a.access.Recheck())
	}
	checkRequest(t, first.release())
	checkRequest(t, second.release())
	f.peer.checkCalls(t, 1, first.id)
}

func TestContainerTrust(t *testing.T) {
	f := newContainerFixture(t)
	putRequestFile(t, f.home+"/.sbx/config.yaml", "trust_host_cas: false")
	s := f.execute(t, f.launch())
	launchDecision(t, s, nextReview(t, s, host.Prompt_PROJECT_TRUST), host.Decision_RESTRICT)
	_, err := s.Recv()
	restricted := f.acquire(t, f.resolved(t, err), containerImage, nil)
	normal := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	l := f.launch()
	l.NoConfig = true
	noConfig := f.acquire(t, f.approved(t, l, nil), containerImage, nil)
	if normal.id == restricted.id || normal.id == noConfig.id || noConfig.id == restricted.id {
		t.Error("mixed restricted, --no-config or configured execution")
	}
	f.revoke(t)
	renewed := f.acquire(t, f.approved(t, l, nil), containerImage, nil)
	if renewed.id == noConfig.id {
		t.Error("reused a revoked approval")
	}
	for _, lease := range []*containerLease{restricted, normal, noConfig, renewed} {
		checkRequest(t, lease.release())
	}
}

func TestContainerOversize(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	if _, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, make([]byte, rpc.MaxMessageBytes)); err == nil || errors.Is(err, state.ErrUnknown) {
		t.Fatalf("expected a local size error rather than an ambiguous mutation: %v", err)
	}
	f.peer.checkCalls(t, 0)
}

func TestContainerCAs(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	empty := f.acquire(t, r, containerImage, nil)
	first := f.acquire(t, r, containerImage, []byte("public-CA-a"))
	second := f.acquire(t, r, containerImage, []byte("public-CA-b"))
	same := f.acquire(t, r, containerImage, []byte("public-CA-a"))
	if empty.id == first.id || empty.id == second.id || first.id == second.id || first.id != same.id {
		t.Error("CA contents not reflected in compatibility")
	}
	putRequestFile(t, f.home+"/.sbx/config.yaml", "trust_host_cas: false")
	off := f.approved(t, f.launch(), nil)
	if _, err := f.runtime.acquire(t.Context(), off.request, off.access, containerImage, []byte("not-approved")); err == nil {
		t.Error("accepted CAs despite opt-out")
	}
	disabled := f.acquire(t, off, containerImage, nil)
	if disabled.id == empty.id {
		t.Error("CA opt-out shared with enabled execution")
	}
	for _, lease := range []*containerLease{empty, first, second, same, disabled} {
		checkRequest(t, lease.release())
	}
	f.peer.checkCalls(t, 4, empty.id, second.id, first.id, disabled.id)
	f.peer.mu.Lock()
	defer f.peer.mu.Unlock()
	for i, want := range []string{"", "public-CA-a", "public-CA-b", ""} {
		if string(f.peer.calls[i].GetCreateContainer().GetHostCaPem()) != want {
			t.Error("incorrect CA bundle")
		}
	}
}

func TestContainerRetire(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	first := f.acquire(t, r, containerImage, nil)
	second := f.acquire(t, r, containerImage, nil)
	first.retire()
	checkRequest(t, first.release())
	f.peer.checkCalls(t, 1)
	select {
	case <-second.lost:
		t.Fatal("retiring admission canceled a peer")
	default:
	}
	fresh := f.acquire(t, r, containerImage, nil)
	if fresh.id == first.id {
		t.Fatal("joined despite unconfirmed health")
	}
	checkRequest(t, second.release())
	checkRequest(t, fresh.release())
	f.peer.checkCalls(t, 2, first.id, fresh.id)
}

func TestContainerLastReleaseRace(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	first := f.acquire(t, r, containerImage, nil)
	done := make(chan error, 1)
	go func() { done <- first.release() }()
	next := f.acquire(t, r, containerImage, nil)
	checkRequest(t, <-done)
	if next.id == first.id {
		f.peer.checkCalls(t, 1)
	} else {
		f.peer.checkCalls(t, 2, first.id)
	}
	checkRequest(t, next.release())
	if next.id == first.id {
		f.peer.checkCalls(t, 1, first.id)
	} else {
		f.peer.checkCalls(t, 2, first.id, next.id)
	}
}

func TestContainerInventory(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	first := f.acquire(t, r, containerImage, nil)
	f.peer.mu.Lock()
	f.peer.ids = []string{"different"}
	f.peer.mu.Unlock()
	if lease, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil); lease != nil || err == nil {
		t.Fatal("missing active container did not fail closed")
	}
	f.peer.checkCalls(t, 1)
	checkRequest(t, first.release())
	f.peer.checkCalls(t, 1, first.id)
}

func TestContainerRollback(t *testing.T) {
	for _, tc := range []string{"rejected", "canceled", "unknown", "ack", "changed"} {
		t.Run(tc, func(t *testing.T) {
			f := newContainerFixture(t)
			l := f.launch()
			l.NoConfig = true
			peer := f.acquire(t, f.approved(t, l, nil), containerImage, nil)
			r := f.fileAccess(t)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			g := f.peer
			var want error
			g.mu.Lock()
			switch tc {
			case "rejected":
				g.reject = true
			case "canceled":
				g.onAck = func() error { cancel(); return nil }
				want = context.Canceled
			case "unknown":
				g.loseReply = true
				want = state.ErrUnknown
			case "ack":
				g.onAck = func() error { return errors.New("lost ACK") }
				want = guest.ErrAck
			case "changed":
				g.onAck = func() error {
					if err := os.Rename(f.home+"/single", f.home+"/moved"); err != nil {
						t.Error(err)
					}
					return nil
				}
			}
			g.mu.Unlock()
			lease, err := f.runtime.acquire(ctx, r.request, r.access, containerImage, nil)
			if lease != nil || err == nil || want != nil && !errors.Is(err, want) {
				t.Fatalf("failed to surface %s: %v", tc, err)
			}
			if len(g.offers) != 1 {
				t.Fatal("missing or repeated file offer")
			}
			offer := <-g.offers
			select {
			case <-offer.stream.Context().Done():
			case <-time.After(2 * time.Second):
				t.Fatal("leaked file stream")
			}
			if tc == "rejected" {
				g.checkCalls(t, 2)
				join := f.acquire(t, f.approved(t, l, nil), containerImage, nil)
				if join.id != peer.id {
					t.Fatal("a failed start invalidated a healthy peer")
				}
				checkRequest(t, join.release())
			} else {
				g.checkCalls(t, 2, offer.ContainerId)
			}
			checkRequest(t, peer.release())
		})
	}
}

func TestContainerUnknownStop(t *testing.T) {
	f := newContainerFixture(t)
	r := f.fileAccess(t)
	first := f.acquire(t, r, containerImage, nil)
	offer := <-f.peer.offers
	f.peer.mu.Lock()
	f.peer.loseReply = true
	f.peer.mu.Unlock()
	for range 2 {
		if err := first.release(); !errors.Is(err, state.ErrUnknown) {
			t.Fatalf("unknown stop: %v", err)
		}
	}
	select {
	case <-offer.stream.Context().Done():
	case <-time.After(2 * time.Second):
		t.Fatal("lost stop leaked file stream")
	}
	f.peer.checkCalls(t, 1, first.id)
}

func TestContainerProject(t *testing.T) {
	f := newContainerFixture(t)
	r := f.approved(t, f.launch(), nil)
	lease, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil)
	checkRequest(t, err)
	checkRequest(t, lease.release())
	g := f.peer
	g.mu.Lock()
	defer g.mu.Unlock()
	if len(g.calls) != 2 || g.acks != 2 || lease.id == "" {
		t.Fatalf("%d mutations, %d acknowledgements, id %q", len(g.calls), g.acks, lease.id)
	}
	project := &wire.Mount{Kind: wire.Mount_PROJECT, Target: "/workspace", Writable: true, Tag: "rw", RelativePath: "project"}
	want := &wire.CreateContainer{ContainerId: lease.id, User: "sandbox", ManifestDigest: string(containerImage), Mounts: []*wire.Mount{project}}
	if !proto.Equal(g.calls[0].GetCreateContainer(), want) || g.calls[1].GetStopContainer().GetContainerId() != lease.id {
		t.Fatal("expected only the approved project and matching stop")
	}
}
