//go:build vm_live

package vm_test

import (
	"context"
	"io"
	"net"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto"
	"sbx/proto/guest"
)

func runtimeMachine(t *testing.T, home string, policy network.Policy) (*state.Owner, *vm.Machine) {
	t.Helper()
	ctx := t.Context()
	s, err := state.Open(home)
	check(t, err)
	project := filepath.Join(home, "project")
	check(t, os.Mkdir(project, 0700))
	check(t, os.Mkdir(filepath.Join(project, ".sbx"), 0700))
	w, err := s.Resolve(project)
	check(t, err)
	o, err := s.Start(ctx, w)
	check(t, err)
	t.Cleanup(func() {
		if err := o.Finish(context.Background(), vm.Detached); err != nil {
			t.Error(err)
			o.Close()
		}
	})
	d, err := o.CreateDisk(ctx, storage.RuntimeSize(vm.RuntimeMemory), 64<<20)
	check(t, err)
	r := o.Record()
	m := boot(t, vm.Config{Mode: guest.Mode_RUNTIME, RunID: r.RunID, Disk: d, Kind: guest.Disk_NEW, Workspace: &r, Policy: &policy})
	check(t, o.SetBootID(ctx, m.Identity.BootId))
	configure(t, m)
	return o, m
}

func run(t *testing.T, m *vm.Machine, id string, args ...string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	s, err := m.Client.Execute(ctx)
	check(t, err)
	p := &guest.Process{Operation: operation(m), ContainerId: id, ProcessId: runID(), Args: append([]string{"/fixture", id}, args...), Environment: map[string]string{"HOME": "/home/sandbox", "PATH": "/bin"}}
	check(t, s.Send(&guest.ExecuteRequest{Frame: &guest.ExecuteRequest_Process{Process: p}}))
	var stdout, stderr string
	for {
		event, err := s.Recv()
		check(t, err)
		if result := event.GetResult(); result != nil {
			code, ok := result.GetExit().GetStatus().(*rpc.Exit_Code)
			if !ok || code.Code != 0 || stdout != "ok" {
				t.Fatalf("workload %s: %v; stdout %q stderr %q", id, result, stdout, stderr)
			}
			_, err = m.Client.Acknowledge(ctx, p.Operation)
			check(t, err)
			check(t, s.CloseSend())
			return
		}
		stdout += string(event.GetOutput().GetStdout())
		stderr += string(event.GetOutput().GetStderr())
	}
}

func share(t *testing.T, m *vm.Machine, r state.Record, path, target string, writable bool) *guest.Mount {
	t.Helper()
	tag, rel, err := m.Share(r, path, writable)
	check(t, err)
	kind := guest.Mount_DIRECTORY
	if target == "/workspace" {
		kind = guest.Mount_PROJECT
	}
	return &guest.Mount{Tag: tag, RelativePath: rel, Target: target, Writable: writable, Kind: kind}
}

func content(t *testing.T, path, want string) {
	t.Helper()
	b, err := os.ReadFile(path)
	check(t, err)
	if string(b) != want {
		t.Fatalf("%s: got %q, want %q", path, b, want)
	}
}

func TestLateImages(t *testing.T) {
	home := directory(t)
	image := prepared(t, home)
	loopback := func() (net.Listener, int) {
		l, err := net.Listen("tcp4", "127.0.0.1:0")
		check(t, err)
		t.Cleanup(func() { l.Close() })
		return l, l.Addr().(*net.TCPAddr).Port
	}
	reverse, allowed := loopback()
	_, denied := loopback()
	owner, m := runtimeMachine(t, home, network.Policy{Default: "deny", Reverse: []uint16{uint16(allowed)}})
	const agentPort = 3333
	for _, reserved := range []uint32{0, 1023, 7100, 7101, ^uint32(0)} {
		if _, err := m.ListenSSH(reserved); err == nil {
			t.Fatalf("accepted reserved port %d", reserved)
		}
	}
	ssh, err := m.ListenSSH(agentPort)
	check(t, err)
	defer ssh.Close()
	if _, err := m.ListenSSH(agentPort); err == nil {
		t.Fatal("replaced active SSH listener")
	}
	sent := make(chan error, 2)
	reply := func(l net.Listener, s string) {
		c, err := l.Accept()
		if err == nil {
			defer c.Close()
			c.SetWriteDeadline(time.Now().Add(time.Second))
			_, err = io.WriteString(c, s)
		}
		sent <- err
	}
	go reply(reverse, "reverse")
	go reply(ssh, "agent")
	first := mountImage(t, m, owner, image, strings.Repeat("a", 64))
	r := owner.Record()
	project := r.Workspace.Path
	check(t, os.WriteFile(project+"/marker", []byte("initial"), 0600))
	projectMount := share(t, m, r, project, "/workspace", true)
	create := func(id, digest string, mounts ...*guest.Mount) {
		t.Helper()
		ct := &guest.CreateContainer{ContainerId: id, ManifestDigest: digest, User: "sandbox", Mounts: mounts}
		if id == "late" {
			ct.AgentPort = agentPort
		}
		apply(t, m, &guest.Mutation{Action: &guest.Mutation_CreateContainer{CreateContainer: ct}})
	}
	create("first", first, projectMount)
	run(t, m, "first")
	content(t, project+"/received", "initial")
	second := mountImage(t, m, owner, image, strings.Repeat("b", 64))
	input, output := directory(t), directory(t)
	check(t, os.WriteFile(input+"/data", []byte("approved"), 0600))
	if _, _, err := m.Share(r, input, false); err == nil {
		t.Fatal("unreserved input accepted")
	}
	check(t, owner.AddMounts(t.Context(), state.Mount{Path: input, Additional: true}, state.Mount{Path: output, Additional: true, Writable: true}))
	r = owner.Record()
	if _, _, err := m.Share(r, input, true); err == nil {
		t.Fatal("upgraded read-only input")
	}
	create("late", second, projectMount, share(t, m, r, input, "/references", false), share(t, m, r, output, "/datasets", true))
	run(t, m, "late", strconv.Itoa(allowed), strconv.Itoa(denied))
	check(t, <-sent)
	check(t, <-sent)
	content(t, output+"/received", "approved")
	content(t, input+"/data", "approved")
	check(t, os.WriteFile(project+"/marker", []byte("updated"), 0600))
	run(t, m, "first")
	content(t, project+"/received", "updated")
	check(t, ssh.Close())
	if _, err := m.ListenSSH(agentPort); err == nil {
		t.Fatal("redirected a revoked port")
	}
	for _, id := range []string{"late", "first"} {
		apply(t, m, &guest.Mutation{Action: &guest.Mutation_StopContainer{StopContainer: &guest.StopContainer{ContainerId: id}}})
	}
	stop(t, m, owner.Record().Disk)
}

func TestLossOfRequiredGateway(t *testing.T) {
	_, m := runtimeMachine(t, directory(t), network.Policy{Default: "deny"})
	check(t, m.Gateway.Close())
	select {
	case <-m.Done():
		if m.Err() == nil {
			t.Fatal("gateway loss not reported")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("runtime remained healthy without its required gateway")
	}
}

func TestRuntime(t *testing.T) {
	owner, m := runtimeMachine(t, directory(t), network.Policy{Default: "deny", Forward: []uint16{4321}})
	if m.Gateway == nil || !slices.Equal(m.Configure.Network.GetForward(), []uint32{4321}) {
		t.Fatal("missing workspace network")
	}
	if _, err := m.DialBuildKit(t.Context()); err == nil {
		t.Fatal("runtime offered BuildKit")
	}
	grant := directory(t)
	file := filepath.Join(directory(t), "approved-file")
	check(t, os.WriteFile(file, []byte("file"), 0600))
	check(t, owner.AddMounts(t.Context(), state.Mount{Path: grant}, state.Mount{Path: file}))
	r := owner.Record()
	if _, _, err := m.Share(r, file, false); err == nil {
		t.Fatal("file approval exposed a directory")
	}
	if _, _, err := m.Share(r, filepath.Dir(file), false); err == nil {
		t.Fatal("file approval extended to its parent")
	}
	original := filepath.Join(directory(t), "original")
	check(t, os.Rename(grant, original))
	check(t, os.Mkdir(grant, 0700))
	if _, _, err := m.Share(r, grant, false); err == nil {
		t.Fatal("shared a replacement instead of the approved directory")
	}
	if vm.Detached(owner.Record()) == nil {
		t.Fatal("live workspace accepted for recovery")
	}
	stop(t, m, owner.Record().Disk)
	select {
	case <-m.Done():
		check(t, m.Err())
	default:
		t.Fatal("stopped machine still active")
	}
	check(t, vm.Detached(owner.Record()))
}
