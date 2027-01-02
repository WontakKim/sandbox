package state_test

import (
	"context"
	"net"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto"
	"sbx/proto/host"
)

func TestWorkspaceHostTransport(t *testing.T) {
	s, home := fixture(t)
	w := project(t, s, filepath.Join(home, "project"))
	o := start(t, s, w)
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	listener, err := o.Listen(ctx, host.Listen)
	check(t, err)
	r := o.Record()
	server, err := host.NewServer(w.ID, r.RunID, host.UnimplementedHostServer{})
	check(t, err)
	go server.Serve(listener)
	defer server.Stop()
	check(t, s.Verify(r))
	expected := &host.Identity{Version: rpc.Version, WorkspaceId: w.ID, RunId: r.RunID, Pid: int64(r.Host.PID)}
	conn, err := host.Connect(ctx, r.Socket, expected)
	check(t, err)
	check(t, conn.Close())
	expected.RunId = "stale-run"
	if conn, err := host.Connect(ctx, r.Socket, expected); err == nil {
		conn.Close()
		t.Fatal("connected with stale run identity")
	}
	check(t, ctx.Err())
	server.Stop()
	if _, err := os.Lstat(r.Socket); err != nil {
		t.Fatal("transport removed the lifecycle owner's socket", err)
	}
	check(t, o.Finish(ctx, nil))
	if _, err := os.Lstat(r.Socket); !os.IsNotExist(err) {
		t.Fatal("teardown left the control socket behind", err)
	}
}

func testListen(path string) (net.Listener, error) {
	l, err := net.Listen("unix", path)
	if err != nil {
		return nil, err
	}
	if err := os.Chmod(path, 0600); err != nil {
		l.Close()
		return nil, err
	}
	return l, nil
}

func TestHostSocket(t *testing.T) {
	_, base := fixture(t)
	home := filepath.Join(base, strings.Repeat("x", 120))
	check(t, os.Mkdir(home, 0700))
	s, err := state.Open(home)
	check(t, err)
	owner := start(t, s, project(t, s, filepath.Join(home, "project")))
	if s.Verify(owner.Record()) == nil {
		t.Fatal("process without socket passed verification")
	}
	var requested string
	listener, err := owner.Listen(t.Context(), func(path string) (net.Listener, error) {
		requested = path
		return testListen(path)
	})
	check(t, err)
	defer listener.Close()
	r := owner.Record()
	if r.Socket != requested || r.Socket != filepath.Join("/private/tmp", "sbx-"+r.RunID, "host.sock") {
		t.Fatal("wrong listener path", r.Socket, requested)
	}
	defer os.Remove(filepath.Dir(r.Socket))
	defer os.Remove(r.Socket)
	parent, err := os.Stat(filepath.Dir(r.Socket))
	check(t, err)
	if len(r.Socket) >= 104 || parent.Mode().Perm() != 0700 {
		t.Fatalf("unsafe socket path: %s, %v", r.Socket, parent.Mode())
	}
	conn, err := net.Dial("unix", r.Socket)
	check(t, err)
	check(t, conn.Close())
	check(t, s.Verify(r))
	stale := r
	stale.Host.Start++
	if s.Verify(stale) == nil {
		t.Fatal("accepted a mismatched process")
	}
	check(t, os.Remove(r.Socket))
	other, err := net.Listen("unix", r.Socket)
	check(t, err)
	defer other.Close()
	if s.Verify(r) == nil {
		t.Fatal("replacement socket accepted")
	}
}

func TestRunResources(t *testing.T) {
	s, home := fixture(t)
	w := project(t, s, filepath.Join(home, "project"))
	owner := start(t, s, w)
	ctx := t.Context()
	disk, err := owner.CreateDisk(ctx, 4<<30, 1<<20)
	check(t, err)
	check(t, disk.Check())
	if _, err := owner.CreateDisk(ctx, 4<<30, 1<<20); err == nil {
		t.Fatal("created a second writable disk")
	}
	const boot = "8db2a4a8-6efc-4a50-9c60-6766832c2880"
	check(t, owner.SetBootID(ctx, boot))
	if err := owner.SetBootID(ctx, "30c8253b-b225-4fc3-b086-396e3211e801"); err == nil {
		t.Fatal("allowed boot identity to change")
	}
	if _, err := owner.CloneImage(ctx, disk, strings.Repeat("1", 64)); err == nil {
		t.Fatal("used a runtime disk as a trusted image")
	}
	source := filepath.Join(home, ".sbx/cache/prepared/builtin/ubuntu/rootfs.ext4")
	check(t, os.MkdirAll(filepath.Dir(source), 0700))
	check(t, os.WriteFile(source, make([]byte, 4096), 0400))
	sealed, err := storage.InspectDisk(source)
	check(t, err)
	if _, err := owner.CloneImage(ctx, sealed, "../escape"); err == nil {
		t.Fatal("accepted path instead of digest")
	}
	digest := strings.Repeat("a", 64)
	clone, err := owner.CloneImage(ctx, sealed, digest)
	check(t, err)
	check(t, os.Remove(source))
	check(t, clone.Check())
	dir := filepath.Join(home, ".sbx/runtime", w.ID)
	if !clone.ReadOnly || clone.Path != filepath.Join(dir, "images", digest+".ext4") || disk.Path != filepath.Join(dir, "disk.ext4") {
		t.Fatal("wrong workspace files", disk, clone)
	}
	reopened, err := state.Open(home)
	check(t, err)
	rows, err := reopened.Records(ctx)
	check(t, err)
	if len(rows) != 1 || !reflect.DeepEqual(rows[0], owner.Record()) || rows[0].BootID != boot || rows[0].Disk != disk || len(rows[0].Images) != 1 || rows[0].Images[0] != clone {
		t.Fatal("incomplete recovery record", rows)
	}
}
