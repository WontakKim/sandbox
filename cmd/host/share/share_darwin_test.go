package share

import (
	"context"
	"errors"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/sys/unix"
	"google.golang.org/grpc"
	"google.golang.org/grpc/test/bufconn"

	"sbx/cmd/host/config"
	"sbx/proto"
	"sbx/proto/guest"
)

type peer struct {
	guest.UnimplementedGuestServer
	streams chan guest.Guest_ShareFilesServer
}

func (p peer) ShareFiles(stream guest.Guest_ShareFilesServer) error {
	select {
	case p.streams <- stream:
	case <-stream.Context().Done():
	}
	<-stream.Context().Done()
	return stream.Context().Err()
}

func connect(t *testing.T) (context.Context, guest.GuestClient, *guest.Identity, <-chan guest.Guest_ShareFilesServer) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	t.Cleanup(cancel)
	streams := make(chan guest.Guest_ShareFilesServer, 1)
	server, err := guest.NewServer(guest.Mode_RUNTIME, "run", "boot", peer{streams: streams})
	check(t, err)
	l := bufconn.Listen(65536)
	go server.Serve(l)
	t.Cleanup(server.Stop)
	conn, err := rpc.NewClient(func(ctx context.Context) (net.Conn, error) { return l.DialContext(ctx) })
	check(t, err)
	t.Cleanup(func() { conn.Close() })
	client := guest.NewGuestClient(conn)
	id, err := guest.Verify(ctx, client, guest.Mode_RUNTIME, "run", "")
	check(t, err)
	return ctx, client, id, streams
}

func approved(t *testing.T) (*config.Access, string) {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	project := config.Project{Path: root + "/project", Home: root + "/home", WorkspaceID: "fixture"}
	check(t, os.MkdirAll(project.Path+"/.sbx", 0700))
	check(t, os.MkdirAll(project.Home+"/data", 0700))
	check(t, os.MkdirAll(project.Home+"/.ssh", 0700))
	path := project.Home + "/.ssh/known_hosts"
	check(t, os.WriteFile(path, []byte("test-only"), 0600))
	check(t, os.WriteFile(project.Path+"/.sbx/config.yaml", []byte("share: [~/data]\n"), 0600))
	var st unix.Stat_t
	check(t, unix.Stat(project.Path, &st))
	project.Identity = config.Identity{Device: st.Dev, Inode: st.Ino}
	approve := func(config.Review) (config.Decision, error) { return config.Approve, nil }
	plan, err := project.Resolve(config.Options{}, approve)
	check(t, err)
	access, err := plan.Authorize(config.Image{Command: "/bin/sh"}, "", approve)
	check(t, err)
	return access, path
}

func TestFileOfferAndRevocation(t *testing.T) {
	ctx, client, id, streams := connect(t)
	a, path := approved(t)
	ready := make(chan *Files, 1)
	go func() {
		files, err := Open(ctx, client, id, "ct", a)
		if err != nil {
			t.Error(err)
		}
		ready <- files
	}()
	var stream guest.Guest_ShareFilesServer
	select {
	case stream = <-streams:
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	frame, err := stream.Recv()
	check(t, err)
	offer := frame.Offer
	if offer.GetContainerId() != "ct" || len(offer.Files) != 1 || strings.Contains(frame.String(), filepath.Dir(path)) {
		t.Fatal("wrong file offer or Host path leak")
	}
	m := offer.Files[0]
	if m.Kind != guest.Mount_FILE || m.Writable || m.FileId == "" || m.Target != "/home/sandbox/.ssh/known_hosts" || m.Tag != "" || m.RelativePath != "" {
		t.Fatal("wrong grant")
	}
	check(t, stream.Send(&guest.FileRequest{Kind: guest.FileRequest_READY}))
	files := <-ready
	if files == nil || len(files.Mounts) != 1 || files.Mounts[0].FileId != m.FileId {
		t.Fatal("container does not receive matching file")
	}
	defer files.Close()
	for _, fileID := range []string{"../sibling", m.FileId} {
		check(t, stream.Send(&guest.FileRequest{Kind: guest.FileRequest_READ, FileId: fileID, Length: 10}))
		got, err := stream.Recv()
		check(t, err)
		if fileID == m.FileId && string(got.Data) != "test-only" || fileID != m.FileId && (len(got.Data) != 0 || got.Status != guest.FileReply_DENIED) {
			t.Fatal("unexpected file data")
		}
	}
	if !hasOpenDescriptor(t, path) {
		t.Fatal("approved descriptor missing while serving the file")
	}
	check(t, files.Close())
	select {
	case <-stream.Context().Done():
	case <-ctx.Done():
		t.Fatal("Host did not revoke stream")
	}
	assertReleased(t, path)
}

func assertReleased(t *testing.T, path string) {
	t.Helper()
	if hasOpenDescriptor(t, path) {
		t.Fatal("approved descriptor remained open")
	}
}

func hasOpenDescriptor(t *testing.T, path string) bool {
	t.Helper()
	var want, got unix.Stat_t
	check(t, unix.Stat(path, &want))
	// ReadDir can stat a /dev/fd entry after its descriptor has closed.
	dir, err := os.Open("/dev/fd")
	check(t, err)
	names, err := dir.Readdirnames(-1)
	check(t, errors.Join(err, dir.Close()))
	for _, name := range names {
		fd, err := strconv.Atoi(name)
		check(t, err)
		err = unix.Fstat(fd, &got)
		if err == unix.EBADF {
			continue
		}
		check(t, err)
		if want.Dev == got.Dev && want.Ino == got.Ino {
			return true
		}
	}
	return false
}

func TestCanceledSetupReleasesFiles(t *testing.T) {
	ctx, client, id, streams := connect(t)
	a, path := approved(t)
	setup, cancel := context.WithCancel(ctx)
	defer cancel()
	failed := make(chan error, 1)
	go func() { _, err := Open(setup, client, id, "ct", a); failed <- err }()
	select {
	case s := <-streams:
		_, err := s.Recv()
		check(t, err)
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	cancel()
	select {
	case err := <-failed:
		if err == nil {
			t.Fatal("missing readiness accepted")
		}
	case <-ctx.Done():
		t.Fatal("Host setup stuck")
	}
	assertReleased(t, path)
}

func TestMalformedFileHandshakeReleasesFiles(t *testing.T) {
	ctx, client, id, streams := connect(t)
	a, path := approved(t)
	result := make(chan error, 1)
	go func() {
		files, err := Open(ctx, client, id, "ct", a)
		if err == nil {
			files.Close()
		}
		result <- err
	}()
	select {
	case s := <-streams:
		frame, err := s.Recv()
		check(t, err)
		check(t, s.Send(&guest.FileRequest{Kind: guest.FileRequest_READY, FileId: frame.Offer.Files[0].FileId, Data: []byte("not a handshake")}))
	case <-ctx.Done():
		t.Fatal(ctx.Err())
	}
	if err := <-result; err == nil || ctx.Err() != nil {
		t.Fatal("ambiguous handshake accepted or stalled")
	}
	assertReleased(t, path)
}

// A canceled stream may never reach the Guest.
type observedClient struct {
	guest.GuestClient
	hasCalledShareFiles atomic.Bool
}

func (c *observedClient) ShareFiles(ctx context.Context, opts ...grpc.CallOption) (guest.Guest_ShareFilesClient, error) {
	c.hasCalledShareFiles.Store(true)
	return c.GuestClient.ShareFiles(ctx, opts...)
}

func TestOpenRequiresApprovedAccessAndRuntime(t *testing.T) {
	ctx, guestClient, id, _ := connect(t)
	client := &observedClient{GuestClient: guestClient}
	a, path := approved(t)
	for _, mode := range []guest.Mode{guest.Mode_PREPARATION, guest.Mode_BUILDER, guest.Mode_RUNTIME} {
		id.Mode = mode
		if mode == guest.Mode_RUNTIME {
			a.Mounts[0].Writable = true
		}
		if _, err := Open(ctx, client, id, "ct", a); err == nil || ctx.Err() != nil {
			t.Fatal("accepted unapproved file access or waited for Guest")
		}
		assertReleased(t, path)
		if client.hasCalledShareFiles.Load() {
			t.Fatalf("Open called ShareFiles for a rejected %v request", mode)
		}
	}
}
