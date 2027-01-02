package workspace

import (
	"context"
	"errors"
	"io"
	"maps"
	"net"
	"os"
	"slices"
	"strconv"
	"testing"
	"time"

	"golang.org/x/crypto/ssh/agent"
	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/state"
	wire "sbx/proto/guest"
)

func checkContainerClaims(t *testing.T, record state.Record, expected ...state.Mount) {
	t.Helper()
	for _, want := range expected {
		found := false
		for _, claim := range record.Mounts {
			if claim.Mount == want {
				found = true
				break
			}
		}
		if !found {
			t.Errorf("missing reservation before publishing: %+v", want)
		}
	}
}

type containerOffer struct {
	*wire.FileOffer
	stream wire.Guest_ShareFilesServer
	lose   chan struct{}
}

func (g *containerGuest) ShareFiles(s wire.Guest_ShareFilesServer) error {
	first, err := s.Recv()
	if err != nil {
		return err
	}
	offer := &containerOffer{first.GetOffer(), s, make(chan struct{})}
	select {
	case g.offers <- offer:
	case <-s.Context().Done():
		return s.Context().Err()
	}
	if g.onOffer != nil {
		g.onOffer()
	}
	if g.stallFiles {
		<-s.Context().Done()
		return s.Context().Err()
	}
	if err := s.Send(&wire.FileRequest{Kind: wire.FileRequest_READY}); err != nil {
		return err
	}
	select {
	case <-s.Context().Done():
		return s.Context().Err()
	case <-offer.lose:
		return errors.New("lost files")
	}
}

func (f *containerFixture) fileAccess(t *testing.T) *requestResult {
	t.Helper()
	f.peer.offers = make(chan *containerOffer, 4)
	putRequestFile(t, f.home+"/single", "only-file")
	putRequestFile(t, f.home+"/sibling", "not-approved")
	checkRequest(t, os.Symlink("single", f.home+"/alias"))
	putRequestFile(t, f.home+"/.sbx/config.yaml", "share: [{source: ~/alias, target: /references}]")
	return f.approved(t, f.launch(), nil)
}

func TestContainerCancelPending(t *testing.T) {
	f := newContainerFixture(t)
	l := f.launch()
	l.NoConfig = true
	healthy := f.acquire(t, f.approved(t, l, nil), containerImage, nil)
	r := f.fileAccess(t)
	f.peer.stallFiles = true
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	result := make(chan error, 1)
	go func() { _, err := f.runtime.acquire(ctx, r.request, r.access, containerImage, nil); result <- err }()
	select {
	case <-f.peer.offers:
	case <-time.After(3 * time.Second):
		t.Fatal("file setup never started")
	}
	released := make(chan error, 1)
	go func() { released <- healthy.release() }()
	select {
	case err := <-released:
		checkRequest(t, err)
	case <-time.After(2 * time.Second):
		t.Error("pending setup blocked an unrelated last release")
	}
	cancel()
	select {
	case err := <-result:
		if !errors.Is(err, context.Canceled) {
			t.Errorf("setup cancellation: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("file handshake outlived canceled command")
	}
	f.peer.checkCalls(t, 1, healthy.id)
}

func TestContainerGrantChangedInFlight(t *testing.T) {
	for _, tc := range []string{"offer", "join", "loss"} {
		t.Run(tc, func(t *testing.T) {
			f := newContainerFixture(t)
			r := f.fileAccess(t)
			revoke := func() {
				if err := os.Remove(f.home + "/alias"); err != nil {
					t.Error(err)
				}
			}
			var first *containerLease
			if tc == "offer" {
				f.peer.onOffer = revoke
			} else {
				first = f.acquire(t, r, containerImage, nil)
				offer := <-f.peer.offers
				f.peer.mu.Lock()
				f.peer.onInventory = revoke
				if tc == "loss" {
					f.peer.onInventory = func() {
						close(offer.lose)
						select {
						case <-first.lost:
						case <-time.After(2 * time.Second):
							t.Error("loss not signaled")
						}
					}
				}
				f.peer.mu.Unlock()
			}
			if lease, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil); err == nil || lease != nil {
				t.Fatal("admitted with invalid grant")
			}
			if first == nil {
				f.peer.checkCalls(t, 0)
			} else {
				checkRequest(t, first.release())
				f.peer.checkCalls(t, 1, first.id)
			}
		})
	}
}

func TestContainerFiles(t *testing.T) {
	f := newContainerFixture(t)
	r := f.fileAccess(t)
	orig := f.runtime.share
	f.runtime.share = func(record state.Record, path string, writable bool) (string, string, error) {
		checkContainerClaims(t, record, state.Mount{Path: f.home + "/single", Additional: true}, state.Mount{Path: f.home + "/alias", Additional: true})
		return orig(record, path, writable)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	a, err := f.runtime.acquire(ctx, r.request, r.access, containerImage, nil)
	checkRequest(t, err)
	b := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	cancel()
	checkRequest(t, a.release())
	if len(f.peer.offers) != 1 || a.id != b.id {
		t.Fatal("expected one live file offer shared by both commands")
	}
	offer := <-f.peer.offers
	if offer.ContainerId != b.id || len(offer.Files) != 1 || offer.Files[0].FileId == "" {
		t.Fatal("missing single-file capability")
	}
	file := &wire.Mount{Kind: wire.Mount_FILE, FileId: offer.Files[0].FileId, Target: "/references"}
	f.peer.mu.Lock()
	mounts := f.peer.calls[0].GetCreateContainer().Mounts
	f.peer.mu.Unlock()
	if len(mounts) != 2 || !proto.Equal(file, offer.Files[0]) || !slices.ContainsFunc(mounts, func(m *wire.Mount) bool { return proto.Equal(m, file) }) {
		t.Fatal("file was not bound by the offered ID alone")
	}
	checkRequest(t, offer.stream.Send(&wire.FileRequest{Kind: wire.FileRequest_READ, FileId: file.FileId, Length: 64}))
	reply, err := offer.stream.Recv()
	checkRequest(t, err)
	if string(reply.Data) != "only-file" {
		t.Fatal("file lost after first command")
	}
	checkRequest(t, b.release())
	select {
	case <-offer.stream.Context().Done():
	case <-time.After(2 * time.Second):
		t.Fatal("file stream not revoked")
	}
	f.peer.checkCalls(t, 1, b.id)
}

func testContainerAgent(t *testing.T) string {
	t.Helper()
	path := agentDirectory(t) + "/host"
	l := agentListener(t, path)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			c.SetDeadline(time.Now().Add(3 * time.Second))
			agent.ServeAgent(agent.NewKeyring(), c)
			c.Close()
		}
	}()
	t.Cleanup(func() { l.Close(); <-done })
	return path
}

func TestContainerGrantLoss(t *testing.T) {
	for _, kind := range []string{"file", "agent"} {
		t.Run(kind, func(t *testing.T) {
			f := newContainerFixture(t)
			f.peer.offers = make(chan *containerOffer, 4)
			putRequestFile(t, f.home+"/single", "approved")
			putRequestFile(t, f.home+"/.sbx/config.yaml", "ssh: {forward_agent: true}\nshare: [{source: ~/single, target: /references}]")
			path := testContainerAgent(t)
			var listener *net.UnixListener
			f.runtime.listenSSH = func(uint32) (net.Listener, error) {
				listener = agentListener(t, agentDirectory(t)+"/guest")
				return listener, nil
			}
			r := f.approved(t, f.launch(), map[string]string{"SSH_AUTH_SOCK": path})
			first := f.acquire(t, r, containerImage, nil)
			offer := <-f.peer.offers
			if kind == "agent" {
				checkRequest(t, listener.Close())
			} else {
				close(offer.lose)
			}
			select {
			case <-first.lost:
			case <-time.After(2 * time.Second):
				t.Fatal("grant loss was not signaled")
			}
			fresh := f.acquire(t, r, containerImage, nil)
			if fresh.id == first.id {
				t.Fatal("reused after grant loss")
			}
			checkRequest(t, first.release())
			join := f.acquire(t, r, containerImage, nil)
			if join.id != fresh.id {
				t.Fatal("late release evicted the replacement")
			}
			checkRequest(t, join.release())
			checkRequest(t, fresh.release())
			f.peer.checkCalls(t, 2, first.id, fresh.id)
		})
	}
}

func TestContainerAgentRollback(t *testing.T) {
	f := newContainerFixture(t)
	putRequestFile(t, f.home+"/.sbx/config.yaml", "ssh: {forward_agent: true}")
	r := f.approved(t, f.launch(), map[string]string{"SSH_AUTH_SOCK": testContainerAgent(t)})
	l := agentListener(t, agentDirectory(t)+"/guest")
	f.runtime.listenSSH = func(uint32) (net.Listener, error) { return l, nil }
	f.peer.reject = true
	if _, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil); err == nil {
		t.Fatal("accepted rejected start")
	}
	f.peer.checkCalls(t, 1)
	if c, err := net.DialTimeout("unix", l.Addr().String(), time.Second); err == nil {
		c.Close()
		t.Fatal("rejected start left an agent listener")
	}
}

func TestContainerAgent(t *testing.T) {
	f := newContainerFixture(t)
	a, b := testContainerAgent(t), testContainerAgent(t)
	putRequestFile(t, f.home+"/.sbx/config.yaml", "ssh: {forward_agent: true}")
	sockets := map[uint32]*net.UnixListener{}
	expected := a
	f.runtime.listenSSH = func(port uint32) (net.Listener, error) {
		checkContainerClaims(t, f.ownerState.Record(), state.Mount{Path: expected})
		if port < 1024 || port == 7100 || port == 7101 || port == ^uint32(0) || sockets[port] != nil {
			return nil, errors.New("invalid or recycled agent port")
		}
		l := agentListener(t, agentDirectory(t)+"/"+strconv.Itoa(int(port)))
		sockets[port] = l
		return l, nil
	}
	approve := func() *requestResult { return f.approved(t, f.launch(), map[string]string{"SSH_AUTH_SOCK": expected}) }
	r := approve()
	checkRequest(t, r.plan.Recheck())
	checkRequest(t, r.access.CheckAgent())
	if err := r.access.Recheck(); err != nil {
		t.Fatalf("live agent-only approval failed recheck (mounts nil=%t count=%d): %v", r.access.Mounts == nil, len(r.access.Mounts), err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	first, err := f.runtime.acquire(ctx, r.request, r.access, containerImage, nil)
	checkRequest(t, err)
	join := f.acquire(t, approve(), containerImage, nil)
	expected = b
	other := f.acquire(t, approve(), containerImage, nil)
	cancel()
	checkRequest(t, first.release())
	if first.id != join.id || first.id == other.id || len(sockets) != 2 {
		t.Fatal("agent reuse did not follow the approved socket")
	}
	f.peer.mu.Lock()
	create := f.peer.calls[0].GetCreateContainer()
	f.peer.mu.Unlock()
	if sockets[create.AgentPort] == nil || len(create.Mounts) != 1 {
		t.Fatal("expected dedicated agent port without socket mount")
	}
	peer := agentFixture{guest: sockets[create.AgentPort]}.connect(t)
	_, err = agent.NewClient(peer).List()
	checkRequest(t, err)
	checkRequest(t, join.release())
	if _, err := peer.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatalf("agent connection not drained: %v", err)
	}
	expected = a
	fresh := f.acquire(t, approve(), containerImage, nil)
	if len(sockets) != 3 {
		t.Error("recycled agent port after release")
	}
	checkRequest(t, other.release())
	checkRequest(t, fresh.release())
	f.peer.checkCalls(t, 3, join.id, other.id, fresh.id)
}

func TestContainerDirectories(t *testing.T) {
	f := newContainerFixture(t)
	data, alias := f.home+"/data", f.home+"/alias"
	checkRequest(t, os.Mkdir(data, 0700))
	checkRequest(t, os.Symlink("data", alias))
	published := map[state.Mount]bool{}
	f.runtime.share = func(r state.Record, path string, writable bool) (string, string, error) {
		published[state.Mount{Path: path, Writable: writable}] = true
		checkContainerClaims(t, r, state.Mount{Path: data, Additional: true}, state.Mount{Path: alias, Additional: true})
		switch {
		case path == f.owner.Path && writable:
			return "rw", "project", nil
		case path == data && writable:
			return "rw", "datasets", nil
		case path == data:
			return "ro", "docs", nil
		default:
			return "", "", errors.New("unexpected directory")
		}
	}
	putRequestFile(t, f.home+"/.sbx/config.yaml", "share: [{source: ~/alias, target: /references}]")
	a := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	b := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	if a.id != b.id {
		t.Error("identical grants failed to share")
	}
	putRequestFile(t, f.home+"/.sbx/config.yaml", "share: [{source: ~/data, target: /datasets, writable: true}]")
	c := f.acquire(t, f.approved(t, f.launch(), nil), containerImage, nil)
	if c.id == a.id {
		t.Error("changed grants shared the old container")
	}
	checkContainerClaims(t, f.ownerState.Record(), state.Mount{Path: data, Additional: true, Writable: true})
	if !maps.Equal(published, map[state.Mount]bool{{Path: f.owner.Path, Writable: true}: true, {Path: data}: true, {Path: data, Writable: true}: true}) {
		t.Error("expected only project and approved canonical directory modes")
	}
	checkRequest(t, a.release())
	checkRequest(t, c.release())
	checkRequest(t, b.release())
	f.peer.checkCalls(t, 2, c.id, a.id)
	f.peer.mu.Lock()
	defer f.peer.mu.Unlock()
	for i, want := range []*wire.Mount{
		{Kind: wire.Mount_DIRECTORY, Tag: "ro", RelativePath: "docs", Target: "/references"},
		{Kind: wire.Mount_DIRECTORY, Tag: "rw", RelativePath: "datasets", Target: "/datasets", Writable: true},
	} {
		mounts := f.peer.calls[i].GetCreateContainer().Mounts
		project := &wire.Mount{Kind: wire.Mount_PROJECT, Target: "/workspace", Writable: true, Tag: "rw", RelativePath: "project"}
		if len(mounts) != 2 || !slices.ContainsFunc(mounts, func(m *wire.Mount) bool { return proto.Equal(m, project) }) || !slices.ContainsFunc(mounts, func(m *wire.Mount) bool { return proto.Equal(m, want) }) {
			t.Error("wrong grant target, mode or device")
		}
	}
}

func TestContainerMountBoundary(t *testing.T) {
	for _, tc := range []string{"overlap", "stale", "changed-during-setup"} {
		t.Run(tc, func(t *testing.T) {
			f := newContainerFixture(t)
			data := f.home + "/data"
			checkRequest(t, os.Mkdir(data, 0700))
			putRequestFile(t, f.home+"/.sbx/config.yaml", "share: [{source: ~/data, target: /datasets}]")
			r := f.approved(t, f.launch(), nil)
			replace := func() { checkRequest(t, os.Rename(data, data+"-old")); checkRequest(t, os.Mkdir(data, 0700)) }
			switch tc {
			case "overlap":
				w, err := f.store.Resolve(data)
				checkRequest(t, err)
				peer, err := f.store.Start(t.Context(), w)
				checkRequest(t, err)
				defer peer.Close()
			case "stale":
				replace()
			}
			published := false
			f.runtime.share = func(state.Record, string, bool) (string, string, error) {
				if tc != "changed-during-setup" || published {
					t.Error("published stale or conflicting share")
				} else {
					published = true
					replace()
				}
				return "rw", "project", nil
			}
			lease, err := f.runtime.acquire(t.Context(), r.request, r.access, containerImage, nil)
			if lease != nil || err == nil || tc == "overlap" && !errors.Is(err, state.ErrOverlap) {
				t.Errorf("did not reject %s: %v", tc, err)
			}
			f.peer.checkCalls(t, 0)
		})
	}
}
