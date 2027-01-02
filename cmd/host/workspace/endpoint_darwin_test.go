package workspace

import (
	"context"
	"errors"
	"io"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"

	"sbx/cmd/host/state"
	"sbx/proto/host"
)

type startupResult struct {
	owner *state.Owner
	err   error
}

func startEndpoint(t *testing.T, ctx context.Context, s Startup) (string, *host.Identity, <-chan startupResult) {
	t.Helper()
	return startEndpointUntil(t, ctx, s, nil)
}

func startEndpointUntil(t *testing.T, ctx context.Context, s Startup, startup context.Context) (string, *host.Identity, <-chan startupResult) {
	t.Helper()
	reader, writer, err := os.Pipe()
	checkPeer(t, err)
	s.Pipe = writer
	done := make(chan startupResult, 1)
	go func() {
		var owner *state.Owner
		var err error
		if startup == nil {
			owner, err = s.Serve(ctx)
		} else {
			owner, err = s.serve(ctx, startup)
		}
		done <- startupResult{owner, err}
	}()
	path, identity, message := readStartup(t, reader)
	if message != "" || !filepath.IsAbs(path) || identity == nil {
		t.Fatalf("unexpected startup reply %q %v: %q", path, identity, message)
	}
	return path, identity, done
}

func awaitEndpoint(t *testing.T, done <-chan startupResult) startupResult {
	t.Helper()
	select {
	case result := <-done:
		return result
	case <-time.After(5 * time.Second):
		t.Fatal("endpoint did not stop")
		return startupResult{}
	}
}

func connectEndpoint(t *testing.T, path string, identity *host.Identity) host.HostClient {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	conn, err := host.Connect(ctx, path, identity)
	checkPeer(t, err)
	t.Cleanup(func() { conn.Close() })
	return host.NewHostClient(conn)
}

type endpointHandler struct {
	host.UnimplementedHostServer
}

func (endpointHandler) Inspect(context.Context, *host.InspectRequest) (*host.InspectReply, error) {
	return &host.InspectReply{Images: []*host.Image{{Name: "verified"}}}, nil
}

func endpointStartup(t *testing.T) Startup {
	peers := newPeers(t)
	return Startup{Peers: peers, Home: os.Getenv("HOME"), Handler: func(*state.Owner) host.HostServer { return endpointHandler{} }}
}

type silentHandler struct {
	host.UnimplementedHostServer
	entered  chan struct{}
	returned chan struct{}
}

func (h silentHandler) Change(stream host.Host_ChangeServer) error {
	close(h.entered)
	defer close(h.returned)
	_, err := stream.Recv()
	return err
}

func TestEndpointDrainSilentPeer(t *testing.T) {
	s := endpointStartup(t)
	h := silentHandler{entered: make(chan struct{}), returned: make(chan struct{})}
	s.Handler = func(*state.Owner) host.HostServer { return h }
	ctx, stop := context.WithCancel(t.Context())
	defer stop()
	path, id, done := startEndpoint(t, ctx, s)
	client := connectEndpoint(t, path, id)
	stream, err := client.Change(t.Context())
	checkPeer(t, err)
	defer stream.CloseSend()
	<-h.entered
	// A different peer receives the server preface but sends no HTTP/2 bytes.
	raw, err := net.Dial("unix", path)
	checkPeer(t, err)
	defer raw.Close()
	checkPeer(t, raw.SetReadDeadline(time.Now().Add(3*time.Second)))
	_, err = io.ReadFull(raw, make([]byte, 1))
	checkPeer(t, err)
	stop()
	awaitEndpoint(t, done)
	select {
	case <-h.returned:
	default:
		t.Fatal("returned with an active handler")
	}
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("abandoned management socket remains: %v", err)
	}
}

func TestEndpointReplacement(t *testing.T) {
	for _, what := range []string{"socket", "directory"} {
		t.Run(what, func(t *testing.T) {
			ctx, stop := context.WithCancel(t.Context())
			defer stop()
			path, _, done := startEndpoint(t, ctx, endpointStartup(t))
			dir := filepath.Dir(path)
			defer os.Remove(dir)
			defer os.Remove(path)
			if what == "socket" {
				checkPeer(t, os.Remove(path))
				checkPeer(t, os.WriteFile(path, []byte("foreign"), 0600))
			} else {
				original := dir + "-original"
				checkPeer(t, os.Rename(dir, original))
				defer os.Remove(original)
				checkPeer(t, os.Mkdir(dir, 0700))
				checkPeer(t, os.Rename(filepath.Join(original, filepath.Base(path)), path))
			}
			stop()
			result := awaitEndpoint(t, done)
			if _, err := os.Lstat(path); err != nil || result.err == nil {
				t.Fatalf("replacement lost or not reported: %v / %v", err, result.err)
			}
		})
	}
}

func TestEndpointAbandoned(t *testing.T) {
	s := endpointStartup(t)
	h := silentHandler{entered: make(chan struct{}), returned: make(chan struct{})}
	s.Handler = func(*state.Owner) host.HostServer { return h }
	startup, expire := context.WithCancel(t.Context())
	defer expire()
	path, id, done := startEndpointUntil(t, t.Context(), s, startup)
	stream, err := connectEndpoint(t, path, id).Change(t.Context())
	checkPeer(t, err)
	defer stream.CloseSend()
	<-h.entered
	expire()
	awaitEndpoint(t, done)
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("handshake or empty stream kept endpoint alive: %v", err)
	}
}

func TestEndpointChange(t *testing.T) {
	s := endpointStartup(t)
	handler := &stopOwner{promptID: "confirm"}
	s.Handler = func(*state.Owner) host.HostServer { return handler }
	startup, expire := context.WithCancel(t.Context())
	defer expire()
	path, identity, done := startEndpointUntil(t, t.Context(), s, startup)
	client := connectEndpoint(t, path, identity)
	first := sendStop(t, client, "first", &host.Stop{All: true})
	prompt := stopPrompt(t, first)
	other := sendStop(t, client, "second", &host.Stop{All: true})
	if _, err := other.Recv(); err == nil || handler.calls.Load() != 1 {
		t.Error("second management request reached the handler")
	}
	checkPeer(t, other.CloseSend())
	expire()
	select {
	case <-done:
		t.Fatal("startup timeout interrupted live consent")
	case <-time.After(2500 * time.Millisecond):
	}
	decideStop(t, first, prompt.Id, host.Decision_APPROVE)
	checkStopCompletion(t, first)
	checkPeer(t, awaitEndpoint(t, done).err)
}

func TestEndpointManagement(t *testing.T) {
	s := endpointStartup(t)
	path, identity, done := startEndpoint(t, t.Context(), s)
	if identity.WorkspaceId != "" || identity.Pid != int64(os.Getpid()) {
		t.Fatal(identity)
	}
	client := connectEndpoint(t, path, identity)
	rows, err := s.Peers.Store.Records(t.Context())
	checkPeer(t, err)
	if len(rows) != 0 {
		t.Fatal("management endpoint claimed a workspace")
	}
	reply, err := client.Inspect(t.Context(), &host.InspectRequest{View: host.InspectRequest_IMAGES})
	checkPeer(t, err)
	if len(reply.Images) != 1 || reply.Images[0].Name != "verified" {
		t.Fatal(reply)
	}
	result := awaitEndpoint(t, done)
	checkPeer(t, result.err)
	if result.owner != nil {
		t.Fatal("management retained a lifecycle lock")
	}
	if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("management socket remains: %v", err)
	}
}
