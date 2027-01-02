package vm

import (
	"context"
	"net"
	"path/filepath"
	"testing"
	"time"

	"google.golang.org/grpc/test/bufconn"

	"sbx/cmd/host/storage"
	"sbx/proto/guest"
)

func TestNativeStartCancellation(t *testing.T) {
	d, err := storage.CreateDisk(filepath.Join(privateDir(t), "working"), 4096, 4096)
	if err != nil {
		t.Fatal(err)
	}
	m := &Machine{disk: d}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	started, release := make(chan struct{}), make(chan struct{})
	done := make(chan error, 1)
	go func() { done <- m.startNative(ctx, func() error { close(started); <-release; return nil }) }()
	<-started
	cancel()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("late start accepted")
		}
	case <-time.After(time.Second):
		t.Fatal("unbounded start")
	}
	if CheckDetached(d) == nil {
		t.Fatal("treated pending native attach as detached")
	}
	close(release)
	for deadline := time.Now().Add(time.Second); ; {
		if CheckDetached(d) == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatal("pending attachment never cleared")
		}
		time.Sleep(time.Millisecond)
	}
}

func TestCancelHandshake(t *testing.T) {
	client, peer := net.Pipe()
	defer peer.Close()
	defer client.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	m := &Machine{mode: guest.Mode_RUNTIME}
	done := make(chan error, 1)
	go func() { done <- m.verify(ctx, client, "run") }()
	peer.SetReadDeadline(time.Now().Add(time.Second))
	if _, err := peer.Read(make([]byte, 128)); err != nil {
		t.Fatal(err)
	}
	cancel()
	select {
	case err := <-done:
		if err == nil || m.Client != nil {
			t.Fatal("published unverified Guest")
		}
	case <-time.After(time.Second):
		t.Fatal("stuck verifying Guest after cancellation")
	}
}

func TestRejectOtherRun(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	server, err := guest.NewServer(guest.Mode_RUNTIME, "previous", "boot", &guest.UnimplementedGuestServer{})
	if err != nil {
		t.Fatal(err)
	}
	defer server.Stop()
	l := bufconn.Listen(1 << 20)
	defer l.Close()
	go server.Serve(l)
	conn, err := l.DialContext(ctx)
	if err != nil {
		t.Fatal(err)
	}
	m := &Machine{mode: guest.Mode_RUNTIME}
	if err := m.verify(ctx, conn, "current"); err == nil || m.Client != nil || m.Identity != nil {
		t.Fatal("exposed a different Guest run")
	}
}

func TestGuestLost(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	server, err := guest.NewServer(guest.Mode_RUNTIME, "run", "boot", &guest.UnimplementedGuestServer{})
	if err != nil {
		t.Fatal(err)
	}
	defer server.Stop()
	l := bufconn.Listen(1 << 20)
	defer l.Close()
	go server.Serve(l)
	conn, err := l.DialContext(ctx)
	if err != nil {
		t.Fatal(err)
	}
	m := &Machine{mode: guest.Mode_RUNTIME}
	if err := m.verify(ctx, conn, "run"); err != nil {
		t.Fatal(err)
	}
	defer m.conn.Close()
	m.watchGuest()
	select {
	case <-m.Done():
		t.Fatal("healthy Guest reported lost")
	default:
	}
	server.Stop()
	select {
	case <-m.Done():
		if m.Err() == nil {
			t.Fatal("unreported Guest loss")
		}
	case <-ctx.Done():
		t.Fatal("Guest loss not observed")
	}
}

func TestVerifiedConnectionCannotRedial(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	client, peer := net.Pipe()
	defer peer.Close()
	defer client.Close()
	dial := onceTransport(client)
	got, err := dial(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if got != client {
		t.Fatal("did not supply selected transport")
	}
	client.Close()
	if _, err := dial(ctx); err == nil {
		t.Fatal("offered another connection without verifying identity")
	}
}
