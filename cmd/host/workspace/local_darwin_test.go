package workspace

import (
	"context"
	"os"
	"slices"
	"strings"
	"testing"
	"time"

	"sbx/cmd/host/network"
	"sbx/proto/host"
)

type localControlPeer struct {
	host.UnimplementedHostServer
	local *localWorkspace
}

func (p localControlPeer) Inspect(ctx context.Context, q *host.InspectRequest) (*host.InspectReply, error) {
	return p.local.inspect(ctx, q)
}

func (p localControlPeer) Execute(stream host.Host_ExecuteServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	launch := frame.GetLaunch()
	a, err := p.local.begin(stream.Context(), launch.GetOperationId())
	if err != nil {
		return err
	}
	defer a.finish()
	_, err = resolveLaunch(os.Getenv("HOME"), p.local.store, p.local.owner.Record().Workspace, launch, stream)
	return err
}

func (p localControlPeer) Change(stream host.Host_ChangeServer) error {
	frame, err := stream.Recv()
	if err != nil {
		return err
	}
	return p.local.stop(frame.GetChange(), stream)
}

func serveLocalControl(t *testing.T, peers Peers, h *admissionHost) host.HostClient {
	t.Helper()
	r := h.owner.Record()
	server, err := host.NewServer(r.Workspace.ID, r.RunID, localControlPeer{local: h.localWorkspace})
	checkPeer(t, err)
	go server.Serve(h.listener)
	t.Cleanup(server.Stop)
	conn, _, err := peers.Connect(t.Context(), r)
	checkPeer(t, err)
	t.Cleanup(func() { conn.Close() })
	return host.NewHostClient(conn)
}

func TestLocalSafeProcessNames(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	h.running(network.Policy{Default: "allow"})
	names := []string{"tool --token private", "/bin/bash\nprivate", "\x1b[2Jprivate", "tool\u202eprivate"}
	for _, name := range names {
		a, err := h.begin(t.Context(), name)
		checkPeer(t, err)
		defer a.finish()
		a.started("ruby", name, false)
	}
	other, err := h.begin(t.Context(), "name")
	checkPeer(t, err)
	defer other.finish()
	other.started("ruby\nprivate", "ruby", false)
	q := &host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: h.owner.Record().Workspace.ID}
	ps, err := client.Inspect(t.Context(), q)
	checkPeer(t, err)
	if len(ps.Processes) != len(names)+1 {
		t.Fatal("unsafe names must not hide the processes")
	}
	for _, p := range ps.Processes {
		for _, name := range []string{p.Command, p.Image} {
			if strings.ContainsAny(name, " \n\x1b\u202e") || strings.Contains(name, "private") {
				t.Errorf("unsafe process field: %q", name)
			}
		}
	}
}

func TestLocalRunningInventory(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	id := h.owner.Record().Workspace.ID
	first, err := h.begin(t.Context(), "private-operation")
	checkPeer(t, err)
	second, err := h.begin(t.Context(), "pending")
	checkPeer(t, err)
	policy := network.Policy{Default: "deny", Forward: []uint16{3000}, Reverse: []uint16{8080}}
	h.running(policy)
	policy.Forward[0] = 4000
	before := time.Now().Unix()
	first.started("ubuntu", "/private directory/bin/bash", true)
	first.started("ruby", "other", false)
	q := &host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: id}
	ps, err := client.Inspect(t.Context(), q)
	checkPeer(t, err)
	if len(ps.Processes) != 1 || strings.Contains(ps.String(), "private") {
		t.Fatalf("expected one safe process: %v", ps)
	}
	p := ps.Processes[0]
	if p.Id != first.id || p.WorkspaceId != id || p.Image != "ubuntu" || p.Command != "bash" ||
		!p.Isolated || p.Status != "running" || p.StartedUnix < before || p.StartedUnix > time.Now().Unix() {
		t.Fatalf("unexpected started process: %v", p)
	}
	checkCount := func(want uint32) {
		t.Helper()
		ls, err := peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: id})
		checkPeer(t, err)
		if len(ls.Workspaces) != 1 {
			t.Fatalf("workspace missing: %v", ls)
		}
		row := ls.Workspaces[0]
		if row.Status != "running" || row.ProcessCount != want || !slices.Equal(row.Forward, []uint32{3000}) || !slices.Equal(row.Reverse, []uint32{8080}) {
			t.Errorf("expected %d running processes with active ports: %v", want, row)
		}
	}
	checkCount(1)
	second.started("ruby", "ruby", false)
	checkCount(2)
	first.finish()
	first.started("ubuntu", "late", true)
	checkCount(1)
	ps, err = peers.Inspect(t.Context(), q)
	checkPeer(t, err)
	if len(ps.Processes) != 1 || ps.Processes[0].Id != second.id || ps.Processes[0].Command != "ruby" || ps.Processes[0].Isolated {
		t.Errorf("wrong process survived: %v", ps)
	}
	second.finish()
	if h.shutdowns.Load() != 1 {
		t.Error("last active command did not trigger shutdown")
	}
}

func TestLocalInspectionScope(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	client := serveLocalControl(t, peers, h)
	r := h.owner.Record()
	id := r.Workspace.ID
	for _, q := range []*host.InspectRequest{
		{View: host.InspectRequest_WORKSPACES},
		{View: host.InspectRequest_WORKSPACES, Id: id[:12]},
		{View: host.InspectRequest_PROCESSES, Id: strings.Repeat("a", 64)},
		{View: host.InspectRequest_PROCESSES, Id: id, Image: "ruby"},
		{View: host.InspectRequest_WORKSPACES, Id: id, Workspace: r.Workspace.Path},
		{View: host.InspectRequest_IMAGES, Id: id},
	} {
		if _, err := client.Inspect(t.Context(), q); err == nil {
			t.Errorf("accepted non-local query: %v", q)
		}
	}
	checkPeer(t, os.Chmod(r.Socket, 0400))
	defer func() { checkPeer(t, os.Chmod(r.Socket, 0600)) }()
	for _, view := range []host.InspectRequest_View{host.InspectRequest_WORKSPACES, host.InspectRequest_PROCESSES} {
		_, err := client.Inspect(t.Context(), &host.InspectRequest{Id: id, View: view})
		if err == nil || strings.Contains(err.Error(), r.Socket) {
			t.Errorf("unsafe inventory on unverified owner: %v", err)
		}
	}
}

func TestLocalStartupInventory(t *testing.T) {
	peers := newPeers(t)
	h := newAdmissionHost(t, peers)
	serveLocalControl(t, peers, h)
	w := h.owner.Record().Workspace
	pending, err := h.begin(t.Context(), "waiting")
	checkPeer(t, err)
	defer pending.finish()
	ls, err := peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_WORKSPACES})
	checkPeer(t, err)
	if len(ls.Workspaces) != 1 {
		t.Fatalf("startup inventory: %v", ls)
	}
	row := ls.Workspaces[0]
	if row.Id != w.ID || row.Path != w.Path || row.Status == "" || row.Status == "running" || row.Status == "recovery required" ||
		row.ProcessCount != 0 || len(row.Forward)+len(row.Reverse) != 0 {
		t.Errorf("unexpected workspace before VM startup: %v", row)
	}
	ps, err := peers.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_PROCESSES})
	checkPeer(t, err)
	if len(ps.Processes) != 0 {
		t.Fatal("pending admission reported as started")
	}
}
