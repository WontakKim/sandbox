package workspace

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

type inventoryPeer struct {
	host.UnimplementedHostServer
	calls     atomic.Int32
	workspace *host.Workspace
	processes []*host.Process
}

func (p *inventoryPeer) Inspect(_ context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	p.calls.Add(1)
	if q.Id != p.workspace.Id {
		return nil, errors.New("expected full local workspace ID")
	}
	switch q.View {
	case host.InspectRequest_WORKSPACES:
		return &host.InspectReply{Workspaces: []*host.Workspace{p.workspace}}, nil
	case host.InspectRequest_PROCESSES:
		return &host.InspectReply{Processes: p.processes}, nil
	default:
		return nil, errors.New("unexpected view")
	}
}

func serveInventory(t *testing.T, peers Peers) *inventoryPeer {
	t.Helper()
	w, err := peers.Store.Resolve(t.TempDir())
	checkPeer(t, err)
	checkPeer(t, os.WriteFile(filepath.Join(w.Path, ".sbx"), []byte("not a configuration directory"), 0600))
	p := &inventoryPeer{
		workspace: &host.Workspace{Id: w.ID, Path: w.Path, Status: "running", ProcessCount: 2, Forward: []uint32{3000}, Reverse: []uint32{9090}},
		processes: []*host.Process{
			{WorkspaceId: w.ID, Id: "one", Image: "ubuntu", Command: "bash", Status: "running"},
			{WorkspaceId: w.ID, Id: "two", Image: "ruby", Command: "/bin/ruby --token secret", Isolated: true, Status: "running", StartedUnix: 123},
		},
	}
	servePeer(t, peers, w.Path, p, "")
	return p
}

func TestInspectWorkspaces(t *testing.T) {
	peers := newPeers(t)
	q := &host.InspectRequest{View: host.InspectRequest_WORKSPACES}
	got, err := peers.Inspect(t.Context(), q)
	if err != nil || len(got.Workspaces) != 0 {
		t.Fatalf("empty store: %v, %v", got, err)
	}
	a, b := serveInventory(t, peers), serveInventory(t, peers)
	q.Id = a.workspace.Id[:12]
	got, err = peers.Inspect(t.Context(), q)
	if err != nil || len(got.Workspaces) != 1 || !proto.Equal(got.Workspaces[0], a.workspace) || b.calls.Load() != 0 {
		t.Fatalf("prefix selection: %v, %v, other calls: %d", got, err, b.calls.Load())
	}
	q.Id = ""
	got, err = peers.Inspect(t.Context(), q)
	checkPeer(t, err)
	seen := make(map[string]*host.Workspace)
	for _, w := range got.Workspaces {
		seen[w.Id] = w
	}
	if len(got.Workspaces) != 2 || !proto.Equal(seen[a.workspace.Id], a.workspace) || !proto.Equal(seen[b.workspace.Id], b.workspace) {
		t.Fatalf("all workspaces: %v", got)
	}
}

func TestInspectProcesses(t *testing.T) {
	peers := newPeers(t)
	a, b := serveInventory(t, peers), serveInventory(t, peers)
	q := &host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: a.workspace.Id, Image: "ruby"}
	got, err := peers.Inspect(t.Context(), q)
	want := &host.Process{WorkspaceId: a.workspace.Id, Id: "two", Image: "ruby", Command: "ruby", Isolated: true, Status: "running", StartedUnix: 123}
	if err != nil || len(got.Processes) != 1 || !proto.Equal(got.Processes[0], want) || b.calls.Load() != 0 {
		t.Fatalf("filtered processes: %v, %v, other calls: %d", got, err, b.calls.Load())
	}
	q.Image = "rub"
	got, err = peers.Inspect(t.Context(), q)
	if err != nil || len(got.Processes) != 0 {
		t.Fatalf("partial image name matched: %v, %v", got, err)
	}
	got, err = peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_PROCESSES})
	if err != nil || len(got.Processes) != 4 || strings.Contains(got.String(), "secret") {
		t.Fatalf("all processes: %v, %v", got, err)
	}
}

func TestInspectInvalidRequests(t *testing.T) {
	peers := newPeers(t)
	p := serveInventory(t, peers)
	for _, q := range []*host.InspectRequest{
		{}, {View: host.InspectRequest_IMAGES},
		{View: host.InspectRequest_WORKSPACES, Image: "ruby"},
		{View: host.InspectRequest_WORKSPACES, Id: p.workspace.Id[:10]},
		{View: host.InspectRequest_PROCESSES, Workspace: p.workspace.Path},
		{View: host.InspectRequest_PROCESSES, Image: "../bad"},
	} {
		if _, err := peers.Inspect(t.Context(), q); err == nil {
			t.Errorf("accepted %v", q)
		}
	}
	if p.calls.Load() != 0 {
		t.Error("invalid request reached a workspace")
	}
}

type invalidInventory struct {
	host.UnimplementedHostServer
	fault string
}

func (p invalidInventory) Inspect(_ context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	switch p.fault {
	case "error":
		return nil, errors.New("secret diagnostic")
	case "unrelated":
		return &host.InspectReply{Workspaces: []*host.Workspace{{Id: "other", Path: "/secret"}}, Processes: []*host.Process{{WorkspaceId: "other", Id: "secret"}}}, nil
	default:
		if q.View == host.InspectRequest_PROCESSES {
			return &host.InspectReply{Processes: []*host.Process{{WorkspaceId: q.Id}}}, nil
		}
		return &host.InspectReply{}, nil
	}
}

func TestInspectUncertainPeer(t *testing.T) {
	for _, fault := range []string{"run", "error", "unrelated", "missing"} {
		t.Run(fault, func(t *testing.T) {
			peers := newPeers(t)
			ok := serveInventory(t, peers)
			bad := servePeer(t, peers, t.TempDir(), invalidInventory{fault: fault}, fault)
			got, err := peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_WORKSPACES})
			if err != nil || len(got.Workspaces) != 2 || len(got.Processes) != 0 || strings.Contains(got.String(), "secret") {
				t.Errorf("workspace inventory with %s: %v, %v", fault, got, err)
			} else {
				seen := map[string]*host.Workspace{}
				for _, w := range got.Workspaces {
					seen[w.Id] = w
				}
				w := seen[bad.Workspace.ID]
				if !proto.Equal(seen[ok.workspace.Id], ok.workspace) || w.GetPath() != bad.Workspace.Path || !strings.Contains(w.GetStatus(), "recovery") {
					t.Errorf("missing verified or recovery row: %v", got)
				}
			}
			_, err = peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_PROCESSES})
			if err == nil || !strings.Contains(err.Error(), bad.Workspace.ID) || !strings.Contains(err.Error(), "sbx ls") || strings.Contains(err.Error(), "secret") {
				t.Errorf("incomplete process inventory: %v", err)
			}
			checkPeer(t, peers.Store.Verify(bad.Record))
		})
	}
}

func leaveExitedOwner(t *testing.T, peers Peers) state.Record {
	t.Helper()
	bin, err := os.Executable()
	checkPeer(t, err)
	home := os.Getenv("HOME")
	child := exec.CommandContext(t.Context(), bin, "-test.run=^TestInspectExitedOwner$", "--", "create-test-owner")
	child.Env = []string{"HOME=" + home, "SBX_TEST_PEER_HOME=" + home}
	output, err := child.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != 23 {
		t.Fatalf("child failed to leave a reservation: %s, %v", output, err)
	}
	rows, err := peers.Store.Records(t.Context())
	checkPeer(t, err)
	for _, r := range rows {
		if r.Host.PID == child.Process.Pid {
			return r
		}
	}
	t.Fatal("missing child state")
	return state.Record{}
}

func TestInspectExitedOwner(t *testing.T) {
	if home := os.Getenv("SBX_TEST_PEER_HOME"); home != "" && os.Args[len(os.Args)-1] == "create-test-owner" {
		store, err := state.Open(home)
		checkPeer(t, err)
		path := filepath.Join(home, "project")
		checkPeer(t, os.Mkdir(path, 0700))
		project, err := store.Resolve(path)
		checkPeer(t, err)
		owner, err := store.Start(t.Context(), project)
		checkPeer(t, err)
		_, err = owner.CreateDisk(t.Context(), 1<<30, 1<<20)
		checkPeer(t, err)
		os.Exit(23)
	}
	peers := newPeers(t)
	r := leaveExitedOwner(t, peers)
	q := &host.InspectRequest{View: host.InspectRequest_WORKSPACES}
	peers.Detached = func(state.Record) error { return errors.New("still attached") }
	got, err := peers.Inspect(t.Context(), q)
	if err != nil || len(got.Workspaces) != 1 || got.Workspaces[0].Id != r.Workspace.ID || !strings.Contains(got.Workspaces[0].Status, "recovery") {
		t.Fatalf("missing recovery state: %v, %v", got, err)
	}
	checkPeer(t, r.Disk.Check())
	peers.Detached = func(seen state.Record) error {
		if seen.Disk != r.Disk || seen.RunID != r.RunID {
			t.Fatal("detachment requested for another run")
		}
		return nil
	}
	got, err = peers.Inspect(t.Context(), q)
	if _, statErr := os.Stat(r.Disk.Path); err != nil || len(got.Workspaces) != 0 || !errors.Is(statErr, os.ErrNotExist) {
		t.Fatalf("verified exit not recovered: %v, %v, disk: %v", got, err, statErr)
	}
}

func TestInspectPartialState(t *testing.T) {
	peers := newPeers(t)
	serveInventory(t, peers)
	path := filepath.Join(os.Getenv("HOME"), ".sbx/state/workspaces/secret.json")
	checkPeer(t, os.WriteFile(path, nil, 0600))
	for _, view := range []host.InspectRequest_View{host.InspectRequest_WORKSPACES, host.InspectRequest_PROCESSES} {
		_, err := peers.Inspect(t.Context(), &host.InspectRequest{View: view})
		if err == nil || strings.Contains(err.Error(), "secret") || !strings.Contains(err.Error(), "recovery") {
			t.Errorf("unsafe %s with corrupt state: %v", view, err)
		}
	}
}

func TestWorkspacePrefix(t *testing.T) {
	// A shared 48-bit prefix is impractical to arrange with temporary directories.
	prefix := "abcdef123456"
	first := prefix + strings.Repeat("0", 52)
	second := prefix + strings.Repeat("1", 52)
	rows := []state.Record{{Workspace: state.Workspace{ID: first}}, {Workspace: state.Workspace{ID: second}}}
	for _, id := range []string{first, second[:13]} {
		selected, err := byPrefix(rows, id)
		if err != nil || len(selected) != 1 || !strings.HasPrefix(selected[0].Workspace.ID, id) {
			t.Errorf("select %q: %v, %v", id, selected, err)
		}
	}
	if _, err := byPrefix(rows, prefix); err == nil || !strings.Contains(err.Error(), "ambiguous") {
		t.Errorf("did not report ambiguous prefix: %v", err)
	}
	if _, err := byPrefix(rows[:1], prefix[:11]); err == nil {
		t.Error("accepted fewer than 12 digits")
	}
	if _, err := byPrefix(rows, "000000000000"); err == nil {
		t.Error("missing workspace reported as an empty list")
	}
}
