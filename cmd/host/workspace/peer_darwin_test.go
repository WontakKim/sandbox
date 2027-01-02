package workspace

import (
	"context"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/state"
	"sbx/proto"
	"sbx/proto/host"
)

func checkPeer(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func newPeers(t *testing.T) Peers {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	checkPeer(t, err)
	t.Setenv("HOME", home)
	store, err := state.Open(home)
	checkPeer(t, err)
	return Peers{Store: store}
}

type testPeer struct {
	state.Record
	finish func()
}

func servePeer(t *testing.T, peers Peers, path string, handler host.HostServer, mismatch string) testPeer {
	t.Helper()
	project, err := peers.Store.Resolve(path)
	checkPeer(t, err)
	owner, err := peers.Store.Start(t.Context(), project)
	checkPeer(t, err)
	listener, err := owner.Listen(t.Context(), host.Listen)
	checkPeer(t, err)
	r := owner.Record()
	id, run := project.ID, r.RunID
	switch mismatch {
	case "workspace":
		id = "other"
	case "run":
		run = "other"
	}
	server, err := host.NewServer(id, run, handler)
	checkPeer(t, err)
	go server.Serve(listener)
	finish := sync.OnceFunc(func() {
		server.Stop()
		if err := owner.Finish(context.Background(), nil); err != nil {
			t.Error(err)
		}
	})
	t.Cleanup(finish)
	return testPeer{r, finish}
}

func TestConnectSilentOwner(t *testing.T) {
	peers := newPeers(t)
	w, err := peers.Store.Resolve(t.TempDir())
	checkPeer(t, err)
	owner, err := peers.Store.Start(t.Context(), w)
	checkPeer(t, err)
	listener, err := owner.Listen(t.Context(), host.Listen)
	checkPeer(t, err)
	ctx, cancel := context.WithTimeout(t.Context(), 15*time.Second)
	defer cancel()
	if _, _, err := peers.Connect(ctx, owner.Record()); err == nil || ctx.Err() != nil {
		t.Errorf("silent owner was not bounded independently: %v, %v", err, ctx.Err())
	}
	checkPeer(t, listener.Close())
	checkPeer(t, owner.Finish(t.Context(), nil))
}

func TestConnectOwner(t *testing.T) {
	peers := newPeers(t)
	peer := servePeer(t, peers, t.TempDir(), host.UnimplementedHostServer{}, "")
	conn, identity, err := peers.Connect(t.Context(), peer.Record)
	checkPeer(t, err)
	defer conn.Close()
	actual, err := host.NewHostClient(conn).Handshake(t.Context(), &rpc.Hello{Version: rpc.Version})
	checkPeer(t, err)
	if !proto.Equal(identity, actual) || identity.WorkspaceId != peer.Workspace.ID || identity.RunId != peer.RunID || identity.Pid != int64(os.Getpid()) {
		t.Fatalf("startup identity %v, connected to %v", identity, actual)
	}
}

func TestConnectRejectsChangedOwner(t *testing.T) {
	for _, mismatch := range []string{"workspace", "run", "local record"} {
		t.Run(mismatch, func(t *testing.T) {
			peers := newPeers(t)
			peer := servePeer(t, peers, t.TempDir(), host.UnimplementedHostServer{}, mismatch)
			if mismatch == "local record" {
				peer.Host.Start++
			}
			if conn, _, err := peers.Connect(t.Context(), peer.Record); err == nil {
				conn.Close()
				t.Fatal("unverified Host accepted")
			}
		})
	}
}
