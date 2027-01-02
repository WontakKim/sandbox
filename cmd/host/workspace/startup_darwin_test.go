package workspace

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	"sbx/proto"
	"sbx/proto/host"
)

// Match the CLI's encoding/json framing, including EOF on the inherited pipe.
func readStartup(t *testing.T, reader *os.File) (string, *host.Identity, string) {
	t.Helper()
	defer reader.Close()
	deadline := time.AfterFunc(8*time.Second, func() { reader.Close() })
	defer deadline.Stop()
	const limit = 16 << 10
	data, err := io.ReadAll(io.LimitReader(reader, limit+1))
	checkPeer(t, err)
	if len(data) > limit || !bytes.HasSuffix(data, []byte("\n")) || bytes.Count(data, []byte("\n")) != 1 || !json.Valid(data) {
		t.Fatalf("invalid startup frame %q", data)
	}
	var frame struct {
		Socket   string         `json:"socket"`
		Identity *host.Identity `json:"identity"`
		Error    string         `json:"error"`
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	checkPeer(t, decoder.Decode(&frame))
	return frame.Socket, frame.Identity, frame.Error
}

type launchHandler struct {
	endpointHandler
	stop func()
}

func (h launchHandler) Execute(stream host.Host_ExecuteServer) error {
	frame, err := stream.Recv()
	if err != nil || frame.GetLaunch() == nil {
		return errors.New("expected launch")
	}
	if err := stream.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Started{Started: &rpc.Started{ProcessId: "started"}}}); err != nil {
		return err
	}
	if _, err := stream.Recv(); err != io.EOF {
		return errors.New("expected end of input")
	}
	h.stop()
	return stream.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Exit{Exit: &rpc.Exit{Status: &rpc.Exit_Code{Code: 17}}}})
}

func TestStartupWorkspace(t *testing.T) {
	s := endpointStartup(t)
	s.Home = filepath.Join(s.Home, strings.Repeat("h", 110))
	checkPeer(t, os.Mkdir(s.Home, 0700))
	store, err := state.Open(s.Home)
	checkPeer(t, err)
	s.Peers.Store = store
	s.Workspace = t.TempDir()
	w, err := store.Resolve(s.Workspace)
	checkPeer(t, err)
	ctx, stop := context.WithCancel(t.Context())
	defer stop()
	owner := make(chan *state.Owner, 1)
	s.Handler = func(o *state.Owner) host.HostServer {
		owner <- o
		return launchHandler{stop: stop}
	}
	startup, expire := context.WithCancel(ctx)
	defer expire()
	path, id, done := startEndpointUntil(t, ctx, s, startup)
	o := <-owner
	if o == nil || id.WorkspaceId != w.ID || id.RunId != o.Record().RunID || path != o.Record().Socket || strings.HasPrefix(path, w.Path+"/") {
		t.Fatalf("wrong launch endpoint: %q %v", path, id)
	}
	client := connectEndpoint(t, path, id)
	stream, err := client.Execute(t.Context())
	checkPeer(t, err)
	launch := &host.Launch{OperationId: "test", Workspace: w.Path, Command: host.Launch_RUN}
	checkPeer(t, stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: launch}}))
	event, err := stream.Recv()
	checkPeer(t, err)
	if event.GetStarted() == nil {
		t.Fatal(event)
	}
	expire()
	for range 2 {
		_, err = client.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_PROCESSES, Id: w.ID})
		checkPeer(t, err)
	}
	checkPeer(t, stream.CloseSend())
	event, err = stream.Recv()
	checkPeer(t, err)
	if event.GetExit().GetCode() != 17 {
		t.Fatal(event)
	}
	result := awaitEndpoint(t, done)
	checkPeer(t, result.err)
	if result.owner != o {
		t.Fatal("lost lifecycle owner")
	}
	if conn, err := net.DialTimeout("unix", path, time.Second); err == nil {
		conn.Close()
		t.Fatal("listener still active")
	}
	if _, err := store.Start(t.Context(), w); !errors.Is(err, storage.ErrBusy) {
		t.Fatalf("lifecycle lock released before VM teardown: %v", err)
	}
	checkPeer(t, o.Finish(t.Context(), nil))
}

func TestStartupNonLaunch(t *testing.T) {
	s := endpointStartup(t)
	s.Workspace = t.TempDir()
	s.Handler = func(*state.Owner) host.HostServer { return launchHandler{stop: func() {}} }
	startup, expire := context.WithCancel(t.Context())
	defer expire()
	ctx, stop := context.WithCancel(t.Context())
	defer stop()
	path, id, done := startEndpointUntil(t, ctx, s, startup)
	client := connectEndpoint(t, path, id)
	_, err := client.Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_WORKSPACES, Id: id.WorkspaceId})
	checkPeer(t, err)
	stream, err := client.Execute(ctx)
	checkPeer(t, err)
	checkPeer(t, stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Decision{Decision: &host.Decision{Choice: host.Decision_APPROVE}}}))
	if _, err := stream.Recv(); err == nil {
		t.Fatal("decision admitted without launch")
	}
	expire()
	select {
	case result := <-done:
		checkPeer(t, result.owner.Finish(t.Context(), nil))
	case <-time.After(4 * time.Second):
		stop()
		checkPeer(t, awaitEndpoint(t, done).owner.Finish(t.Context(), nil))
		t.Fatal("inspection or malformed first request disabled startup abandonment")
	}
}

func TestStartupRoleBoundaries(t *testing.T) {
	t.Run("workspace control", func(t *testing.T) {
		s := endpointStartup(t)
		s.Workspace = t.TempDir()
		h := &stopOwner{promptID: "local"}
		s.Handler = func(*state.Owner) host.HostServer { return h }
		startup, expire := context.WithCancel(t.Context())
		defer expire()
		path, id, done := startEndpointUntil(t, t.Context(), s, startup)
		defer func() {
			expire()
			result := awaitEndpoint(t, done)
			checkPeer(t, result.owner.Finish(t.Context(), nil))
		}()
		client := connectEndpoint(t, path, id)
		for _, op := range []string{"disconnect", "decline"} {
			stream := sendStop(t, client, op, &host.Stop{Id: id.WorkspaceId, Force: true})
			prompt := stopPrompt(t, stream)
			if op == "decline" {
				decideStop(t, stream, prompt.Id, host.Decision_CANCEL)
			}
			checkPeer(t, stream.CloseSend())
			if _, err := stream.Recv(); err == nil {
				t.Fatal("unexpected stop completion")
			}
		}
		if h.calls.Load() != 2 || h.approved.Load() != 0 {
			t.Fatal("workspace control claimed the management endpoint")
		}
		if _, err := client.Handshake(t.Context(), &rpc.Hello{Version: rpc.Version}); err != nil {
			t.Fatal("rejected preflight stopped workspace", err)
		}
	})
	t.Run("management Execute", func(t *testing.T) {
		s := endpointStartup(t)
		s.Handler = func(*state.Owner) host.HostServer { return launchHandler{stop: func() {}} }
		startup, expire := context.WithCancel(t.Context())
		defer expire()
		ctx, stop := context.WithCancel(t.Context())
		defer stop()
		path, id, done := startEndpointUntil(t, ctx, s, startup)
		client := connectEndpoint(t, path, id)
		stream, err := client.Execute(t.Context())
		checkPeer(t, err)
		err = stream.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: &host.Launch{Command: host.Launch_RUN}}})
		if err != nil && err != io.EOF {
			t.Fatal(err)
		}
		checkPeer(t, stream.CloseSend())
		if event, err := stream.Recv(); err == nil {
			t.Error("management dispatched launch", event)
		}
		expire()
		awaitEndpoint(t, done)
	})
}

func TestStartupJoin(t *testing.T) {
	for _, mode := range []string{"verified", "workspace", "run", "partial"} {
		t.Run(mode, func(t *testing.T) {
			s := endpointStartup(t)
			s.Workspace = t.TempDir()
			peer := servePeer(t, s.Peers, s.Workspace, endpointHandler{}, mode)
			if mode == "partial" {
				checkPeer(t, os.Mkdir(filepath.Join(s.Home, ".sbx/runtime/unknown"), 0700))
			}
			s.Handler = func(*state.Owner) host.HostServer { t.Fatal("created a second local service"); return nil }
			reader, writer, err := os.Pipe()
			checkPeer(t, err)
			s.Pipe = writer
			owner, err := s.Serve(t.Context())
			path, id, message := readStartup(t, reader)
			if owner != nil {
				t.Fatal("join retained ownership")
			}
			if mode == "verified" {
				checkPeer(t, err)
				if message != "" || path != peer.Socket || id.GetRunId() != peer.RunID || id.GetWorkspaceId() != peer.Workspace.ID {
					t.Fatal(path, id, message)
				}
				connectEndpoint(t, path, id)
			} else if err == nil || path != "" || id != nil || message == "" || strings.Contains(message, s.Home) {
				t.Fatalf("unverified owner: %q %v %q, %v", path, id, message, err)
			}
			checkPeer(t, s.Peers.Store.Verify(peer.Record))
		})
	}
}

func TestStartupUnpublished(t *testing.T) {
	s := endpointStartup(t)
	s.Workspace = t.TempDir()
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	defer reader.Close()
	fd := int(writer.Fd())
	checkPeer(t, unix.SetNonblock(fd, true))
	for {
		_, err = unix.Write(fd, make([]byte, 512))
		if errors.Is(err, unix.EAGAIN) {
			break
		}
		checkPeer(t, err)
	}
	s.Pipe = writer
	elected := make(chan state.Record, 1)
	s.Handler = func(o *state.Owner) host.HostServer {
		elected <- o.Record()
		return endpointHandler{}
	}
	done := make(chan startupResult, 1)
	go func() { o, err := s.Serve(t.Context()); done <- startupResult{o, err} }()
	// The state record may already be visible to management clients.
	ctx, cancel := context.WithTimeout(t.Context(), time.Second)
	defer cancel()
	conn, _, err := s.Peers.Connect(ctx, <-elected)
	if err == nil {
		defer conn.Close()
		if _, err := host.NewHostClient(conn).Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_PROCESSES}); err == nil {
			t.Error("dispatched a request before startup was committed")
		}
	}
	select {
	case result := <-done:
		if result.err == nil || result.owner != nil {
			t.Fatal("published despite full pipe")
		}
	case <-time.After(2 * time.Second):
		t.Error("startup blocked on inherited pipe")
		reader.Close()
		awaitEndpoint(t, done)
	}
}

func TestStartupConcurrent(t *testing.T) {
	s := endpointStartup(t)
	s.Workspace = t.TempDir()
	ctx, stop := context.WithCancel(t.Context())
	defer stop()
	// The first launcher disappears between election and its pipe handoff.
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	checkPeer(t, reader.Close())
	first := s
	first.Pipe = writer
	elected, release := make(chan state.Record, 1), make(chan struct{})
	first.Handler = func(o *state.Owner) host.HostServer {
		elected <- o.Record()
		<-release
		return endpointHandler{}
	}
	lost := make(chan error, 1)
	go func() { _, err := first.Serve(ctx); lost <- err }()
	old := <-elected
	const launches = 5
	results := make(chan startupResult, launches)
	readers := make([]*os.File, launches)
	for i := range readers {
		next := s
		readers[i], next.Pipe, err = os.Pipe()
		checkPeer(t, err)
		go func() { o, err := next.Serve(ctx); results <- startupResult{o, err} }()
	}
	select {
	case result := <-results:
		t.Errorf("launcher returned before startup finished: %v", result.err)
		results <- result
	case <-time.After(150 * time.Millisecond):
	}
	close(release)
	if err := <-lost; err == nil {
		t.Error("abandoned startup succeeded")
	}
	var run string
	for _, reader := range readers {
		path, id, message := readStartup(t, reader)
		if message != "" || id.GetWorkspaceId() != old.Workspace.ID || id.GetRunId() == old.RunID || run != "" && run != id.GetRunId() {
			t.Errorf("startup lost or split: %q %v %q", path, id, message)
			continue
		}
		run = id.RunId
		connectEndpoint(t, path, id)
	}
	stop()
	owners := 0
	for range launches {
		result := awaitEndpoint(t, results)
		if result.err != nil {
			t.Error(result.err)
		}
		if result.owner != nil {
			owners++
			checkPeer(t, result.owner.Finish(t.Context(), nil))
		}
	}
	if owners != 1 {
		t.Fatalf("got %d owners", owners)
	}
}

func TestStartupInheritedPipe(t *testing.T) {
	if home := os.Getenv("SBX_TEST_MANAGEMENT_HOME"); home != "" {
		store, err := state.Open(home)
		checkPeer(t, err)
		s := Startup{Peers: Peers{Store: store}, Home: home, Pipe: os.NewFile(3, "startup"),
			Handler: func(*state.Owner) host.HostServer { return endpointHandler{} }}
		_, err = s.Serve(t.Context())
		checkPeer(t, err)
		return
	}
	home, err := filepath.EvalSymlinks(t.TempDir())
	checkPeer(t, err)
	bin, err := os.Executable()
	checkPeer(t, err)
	ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
	defer cancel()
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	child := exec.CommandContext(ctx, bin, "-test.run=^TestStartupInheritedPipe$")
	child.Dir = "/"
	child.Env = []string{"HOME=" + home, "SBX_TEST_MANAGEMENT_HOME=" + home}
	child.ExtraFiles = []*os.File{writer}
	checkPeer(t, child.Start())
	checkPeer(t, writer.Close())
	path, id, message := readStartup(t, reader)
	if message != "" || id.GetPid() != int64(child.Process.Pid) || id.GetWorkspaceId() != "" {
		t.Fatalf("unexpected child reply: %v %q", id, message)
	}
	_, err = connectEndpoint(t, path, id).Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_IMAGES})
	checkPeer(t, err)
	checkPeer(t, child.Wait())
}

func TestStartupRecovery(t *testing.T) {
	if home := os.Getenv("SBX_TEST_EXITED_STARTUP"); home != "" {
		store, err := state.Open(home)
		checkPeer(t, err)
		w, err := store.Resolve(os.Getenv("SBX_TEST_PROJECT"))
		checkPeer(t, err)
		o, err := store.Start(t.Context(), w)
		checkPeer(t, err)
		_, err = o.CreateDisk(t.Context(), 4<<30, 1<<20)
		checkPeer(t, err)
		return // Exit without Finish to leave a real stale owner.
	}
	s := endpointStartup(t)
	s.Workspace = t.TempDir()
	s.Peers.Detached = vm.Detached
	bin, err := os.Executable()
	checkPeer(t, err)
	child := exec.CommandContext(t.Context(), bin, "-test.run=^TestStartupRecovery$")
	child.Env = []string{"HOME=" + s.Home, "SBX_TEST_PROJECT=" + s.Workspace, "SBX_TEST_EXITED_STARTUP=" + s.Home}
	if output, err := child.CombinedOutput(); err != nil {
		t.Fatalf("exited owner: %v %s", err, output)
	}
	rows, err := s.Peers.Store.Records(t.Context())
	checkPeer(t, err)
	if len(rows) != 1 || rows[0].Host.PID != child.Process.Pid {
		t.Fatal(rows)
	}
	r := rows[0]
	held, err := storage.TryLock(r.Disk.Path)
	checkPeer(t, err)
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	s.Pipe = writer
	owner, err := s.Serve(t.Context())
	path, id, message := readStartup(t, reader)
	if owner != nil || err == nil || path != "" || id != nil || message == "" {
		t.Fatal("recovered despite held disk")
	}
	checkPeer(t, r.Disk.Check())
	checkPeer(t, held.Close())
	ctx, stop := context.WithCancel(t.Context())
	defer stop()
	path, id, done := startEndpoint(t, ctx, s)
	connectEndpoint(t, path, id)
	stop()
	result := awaitEndpoint(t, done)
	checkPeer(t, result.err)
	checkPeer(t, result.owner.Finish(t.Context(), vm.Detached))
	if _, err := os.Lstat(r.Disk.Path); !errors.Is(err, os.ErrNotExist) || id.WorkspaceId != r.Workspace.ID || id.RunId == r.RunID {
		t.Fatalf("unsafe recovery: %v %v", id, err)
	}
}

func TestStartupRollback(t *testing.T) {
	for _, failure := range []string{"reader gone", "canceled", "missing handler", "guard replaced", "project replaced"} {
		t.Run(failure, func(t *testing.T) {
			s := endpointStartup(t)
			s.Workspace = t.TempDir()
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			reader, writer, err := os.Pipe()
			checkPeer(t, err)
			s.Pipe = writer
			if failure == "reader gone" {
				checkPeer(t, reader.Close())
			}
			var elected *state.Owner
			s.Handler = func(o *state.Owner) host.HostServer {
				elected = o
				switch failure {
				case "canceled":
					cancel()
				case "missing handler":
					return nil
				case "guard replaced":
					locks, err := filepath.Glob(filepath.Join(s.Home, ".sbx/state/locks/startup-*.lock"))
					checkPeer(t, err)
					if len(locks) != 1 {
						t.Fatal(locks)
					}
					checkPeer(t, os.Rename(locks[0], locks[0]+".old"))
					checkPeer(t, os.WriteFile(locks[0], nil, 0600))
				case "project replaced":
					checkPeer(t, os.Rename(s.Workspace, s.Workspace+".old"))
					checkPeer(t, os.Mkdir(s.Workspace, 0700))
				}
				return endpointHandler{}
			}
			bounded, end := context.WithTimeout(ctx, time.Second)
			defer end()
			owner, err := s.Serve(bounded)
			if elected == nil || owner != nil || err == nil {
				t.Errorf("unexpected startup result: %p / %p / %v", elected, owner, err)
			}
			if failure != "reader gone" {
				path, id, message := readStartup(t, reader)
				if id != nil || path != "" || message == "" {
					t.Errorf("advertised a failed startup: %q %v %q", path, id, message)
				}
			}
			rows, err := s.Peers.Store.Records(t.Context())
			checkPeer(t, err)
			if len(rows) != 0 {
				t.Error("unpublished owner left a record")
				checkPeer(t, elected.Finish(t.Context(), nil))
			}
			if _, err := os.Lstat(elected.Record().Socket); !errors.Is(err, os.ErrNotExist) {
				t.Errorf("orphaned listener: %v", err)
			}
		})
	}
}

func TestStartupInvalidWorkspace(t *testing.T) {
	s := endpointStartup(t)
	t.Chdir(t.TempDir())
	for _, path := range []string{".", filepath.Join(t.TempDir(), "secret\ninput")} {
		s.Workspace = path
		reader, writer, err := os.Pipe()
		checkPeer(t, err)
		s.Pipe = writer
		ctx, stop := context.WithTimeout(t.Context(), time.Second)
		owner, err := s.Serve(ctx)
		stop()
		if owner != nil {
			checkPeer(t, owner.Finish(t.Context(), nil))
		}
		socket, id, message := readStartup(t, reader)
		if err == nil || owner != nil || socket != "" || id != nil || message == "" || strings.Contains(message, "secret") {
			t.Fatalf("unsafe startup result: %q %v %q", socket, id, message)
		}
	}
}

func TestStartupNamedPipe(t *testing.T) {
	name := filepath.Join(t.TempDir(), "fifo")
	checkPeer(t, unix.Mkfifo(name, 0600))
	reader, err := os.OpenFile(name, os.O_RDONLY|unix.O_NONBLOCK, 0)
	checkPeer(t, err)
	defer reader.Close()
	writer, err := os.OpenFile(name, os.O_WRONLY|unix.O_NONBLOCK, 0)
	checkPeer(t, err)
	defer writer.Close()
	_, err = (Startup{Pipe: writer}).Serve(t.Context())
	if n, _ := unix.Read(int(reader.Fd()), make([]byte, 1)); n > 0 || err == nil {
		t.Fatal("reported through a named FIFO rather than the private pipe")
	}
}

func TestStartupPipeDirection(t *testing.T) {
	s := endpointStartup(t)
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	defer reader.Close()
	defer writer.Close()
	s.Pipe = reader
	s.Handler = func(*state.Owner) host.HostServer {
		t.Error("bound a service without a writable startup pipe")
		return nil
	}
	if _, err := s.Serve(t.Context()); err == nil {
		t.Fatal("accepted pipe read end")
	}
}

func TestStartupWrongDescriptor(t *testing.T) {
	file, err := os.CreateTemp(t.TempDir(), "unrelated")
	checkPeer(t, err)
	defer file.Close()
	if _, err := (Startup{Pipe: file}).Serve(t.Context()); err == nil {
		t.Fatal("regular file accepted as a startup pipe")
	}
	info, err := os.Stat(file.Name())
	checkPeer(t, err)
	if info.Size() != 0 {
		t.Fatal("wrote startup data to an unrelated descriptor")
	}
}

func TestStartupNoStore(t *testing.T) {
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	owner, err := (Startup{Pipe: writer}).Serve(t.Context())
	path, identity, message := readStartup(t, reader)
	if err == nil || owner != nil || path != "" || identity != nil || message == "" {
		t.Fatalf("expected only a startup error: %q %v %q, %v", path, identity, message, err)
	}
}
