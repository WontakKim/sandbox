package network

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"slices"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"testing/synctest"
	"time"
)

type guestPeer struct {
	listeners func(context.Context, []uint16) ([]uint16, error)
	dial      func(context.Context, uint16) (Stream, error)
}

func (p guestPeer) ListeningPorts(ctx context.Context, ports []uint16) ([]uint16, error) {
	return p.listeners(ctx, ports)
}

func (p guestPeer) DialLocalhost(ctx context.Context, port uint16) (Stream, error) {
	return p.dial(ctx, port)
}

func freePort(t *testing.T) uint16 {
	t.Helper()
	listener, port := localService(t)
	listener.Close()
	return port
}

func assertClosed(t *testing.T, port uint16) {
	t.Helper()
	client, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", port), time.Second)
	if client != nil {
		client.Close()
	}
	if !errors.Is(err, syscall.ECONNREFUSED) {
		t.Fatalf("expected port %d closed, got %v", port, err)
	}
}

func TestForwardRejectsInvalidReport(t *testing.T) {
	port, other := freePort(t), freePort(t)
	for _, result := range []struct {
		ports []uint16
		err   error
	}{
		{[]uint16{other}, nil}, {[]uint16{port, port}, nil}, {[]uint16{port, other}, nil}, {[]uint16{port}, errors.New("private-marker")},
	} {
		gateway := openGateway(t, Policy{Default: "deny", Forward: []uint16{port}})
		peer := guestPeer{listeners: func(ctx context.Context, requested []uint16) ([]uint16, error) {
			requested[0] = other
			return result.ports, result.err
		}}
		err := gateway.StartForwarding(peer, func(err error) { t.Error(err) })
		if err == nil || strings.Contains(err.Error(), "private-marker") {
			t.Fatalf("unsafe startup with %+v: %v", result, err)
		}
		assertClosed(t, port)
		assertClosed(t, other)
	}
}

func TestForwardBinding(t *testing.T) {
	port := freePort(t)
	listener, err := listenLocal(t.Context(), port)
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	if listener.Addr().String() != fmt.Sprintf("127.0.0.1:%d", port) {
		t.Fatalf("unexpected bind address: %v", listener.Addr())
	}
	// On Darwin, SO_REUSEADDR can shadow another service's wildcard listener.
	raw, err := listener.SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	if err := raw.Control(func(fd uintptr) {
		if reuse, err := syscall.GetsockoptInt(int(fd), syscall.SOL_SOCKET, syscall.SO_REUSEADDR); err != nil || reuse != 0 {
			t.Errorf("forward socket may shadow another service: reuse=%d, err=%v", reuse, err)
		}
	}); err != nil {
		t.Fatal(err)
	}
}

func TestForwardConflict(t *testing.T) {
	t.Run("startup", func(t *testing.T) { checkConflict(t, false) })
	t.Run("late", func(t *testing.T) { checkConflict(t, true) })
}

func checkConflict(t *testing.T, late bool) {
	owner, port := localService(t)
	other := freePort(t)
	address := owner.Addr().String()
	gateway := openGateway(t, Policy{Default: "deny", Forward: []uint16{port, other}})
	warnings := make(chan error, 4)
	peer := guestPeer{
		listeners: func(ctx context.Context, ports []uint16) ([]uint16, error) {
			if late {
				late = false
				return nil, nil
			}
			return ports, nil
		},
		dial: func(ctx context.Context, requested uint16) (Stream, error) {
			if requested != port && requested != other {
				t.Errorf("unapproved port %d", requested)
			}
			return nil, errors.New("private-marker")
		},
	}
	if err := gateway.StartForwarding(peer, func(err error) { warnings <- err }); err != nil {
		t.Fatal(err)
	}
	select {
	case warning := <-warnings:
		if !strings.Contains(warning.Error(), address) || !strings.Contains(warning.Error(), "another port") {
			t.Fatalf("missing conflict guidance: %v", warning)
		}
	case <-time.After(time.Second):
		t.Fatal("no conflict warning")
	}
	client, err := net.DialTimeout("tcp4", address, time.Second)
	if err != nil {
		t.Fatal(err)
	}
	if err := owner.SetDeadline(time.Now().Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	server, err := owner.AcceptTCP()
	if err != nil {
		t.Fatalf("original listener displaced: %v", err)
	}
	client.Close()
	if err := server.SetDeadline(time.Now().Add(time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, err := server.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatalf("original service did not receive EOF: %v", err)
	}
	server.Close()
	owner.Close()
	for _, target := range []uint16{other, port} {
		deadline := time.Now().Add(3 * time.Second)
		for {
			client, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", target), time.Second)
			if err == nil {
				client.Close()
				break
			}
			if !errors.Is(err, syscall.ECONNREFUSED) || time.Now().After(deadline) {
				t.Fatalf("port %d not available: %v", target, err)
			}
			time.Sleep(10 * time.Millisecond)
		}
		select {
		case warning := <-warnings:
			if strings.Contains(warning.Error(), "private-marker") || !strings.Contains(warning.Error(), fmt.Sprintf("127.0.0.1:%d", target)) {
				t.Fatalf("unsafe relay failure: %v", warning)
			}
		case <-time.After(time.Second):
			t.Fatalf("no relay on port %d", target)
		}
	}
}

func TestMonitorLoss(t *testing.T) {
	port := freePort(t)
	gateway := openGateway(t, Policy{Default: "deny", Forward: []uint16{port}})
	warnings := make(chan error, 1)
	first := true
	peer := guestPeer{listeners: func(ctx context.Context, requested []uint16) ([]uint16, error) {
		if first {
			first = false
			return requested, nil
		}
		return nil, errors.New("private-marker")
	}}
	if err := gateway.StartForwarding(peer, func(err error) { warnings <- err }); err != nil {
		t.Fatal(err)
	}
	if err := gateway.ForwardError(); err != nil {
		t.Fatal(err)
	}
	select {
	case warning := <-warnings:
		if !strings.Contains(warning.Error(), "monitor") || strings.Contains(warning.Error(), "private-marker") {
			t.Fatalf("unsafe monitor diagnostic: %v", warning)
		}
	case <-time.After(3 * time.Second):
		t.Fatal("no warning on monitor loss")
	}
	if gateway.ForwardError() == nil {
		t.Fatal("monitor loss not visible to workspace admission")
	}
	assertClosed(t, port)
	resolveGateway(t, attachment(t, gateway))
}

func TestLinkFailureCancelsPendingReport(t *testing.T) {
	port := freePort(t)
	gateway, err := Open(Policy{Default: "deny", Forward: []uint16{port}})
	if err != nil {
		t.Fatal(err)
	}
	defer gateway.Close()
	pending := make(chan struct{})
	first := true
	peer := guestPeer{listeners: func(ctx context.Context, requested []uint16) ([]uint16, error) {
		if first {
			first = false
			return requested, nil
		}
		close(pending)
		<-ctx.Done()
		return requested, nil
	}}
	if err := gateway.StartForwarding(peer, func(err error) { t.Error(err) }); err != nil {
		t.Fatal(err)
	}
	select {
	case <-pending:
	case <-time.After(3 * time.Second):
		t.Fatal("no pending guest report")
	}
	if err := gateway.host.Close(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gateway.Done():
	case <-time.After(time.Second):
		t.Fatal("link failure was not reported")
	}
	if gateway.Err() == nil || gateway.Close() == nil {
		t.Fatal("datagram link failure treated as a clean shutdown")
	}
	assertClosed(t, port)
}

type guestStream struct {
	*net.TCPConn
	closes *atomic.Int32
}

func (s guestStream) Close() error {
	s.closes.Add(1)
	return s.TCPConn.Close()
}

func TestForwardTracksListeners(t *testing.T) {
	var closes atomic.Int32
	port := freePort(t)
	gateway := openGateway(t, Policy{Default: "allow", Forward: []uint16{port}})
	reports := make(chan []uint16, 1)
	reports <- nil
	pending := make(chan struct{}, 1)
	service, _ := localService(t)
	peer := guestPeer{
		listeners: func(ctx context.Context, requested []uint16) ([]uint16, error) {
			select {
			case pending <- struct{}{}:
			case <-ctx.Done():
				return nil, ctx.Err()
			}
			select {
			case live := <-reports:
				return live, nil
			case <-ctx.Done():
				return []uint16{port}, nil
			}
		},
		dial: func(ctx context.Context, requested uint16) (Stream, error) {
			conn, err := (&net.Dialer{}).DialContext(ctx, "tcp4", service.Addr().String())
			if err != nil {
				return nil, err
			}
			return guestStream{conn.(*net.TCPConn), &closes}, nil
		},
	}
	if err := gateway.StartForwarding(peer, func(err error) { t.Error(err) }); err != nil {
		t.Fatal(err)
	}
	waitReport := func() {
		t.Helper()
		select {
		case <-pending:
		case <-time.After(3 * time.Second):
			t.Fatal("no listener update requested")
		}
	}
	waitReport()
	assertClosed(t, port)
	waitReport()
	for i := 0; i < 2; i++ {
		reports <- []uint16{port}
		waitReport()
		client, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", port), time.Second)
		if err != nil {
			t.Fatal(err)
		}
		defer client.Close()
		deadline := time.Now().Add(4 * time.Second)
		if err := client.SetDeadline(deadline); err != nil {
			t.Fatal(err)
		}
		if err := service.SetDeadline(deadline); err != nil {
			t.Fatal(err)
		}
		server, err := service.AcceptTCP()
		if err != nil {
			t.Fatal(err)
		}
		defer server.Close()
		if _, err := server.Write([]byte("!")); err != nil {
			t.Fatal(err)
		}
		if got, err := io.ReadAll(io.LimitReader(client, 1)); err != nil || string(got) != "!" {
			t.Fatalf("relay not started: %q, %v", got, err)
		}
		if i == 0 {
			reports <- nil
			waitReport()
		} else if err := gateway.Close(); err != nil {
			t.Fatal(err)
		}
		if _, err := client.Read(make([]byte, 1)); !errors.Is(err, io.EOF) && !errors.Is(err, syscall.ECONNRESET) {
			t.Fatalf("active client not released: %v", err)
		}
		if got := closes.Load(); got != int32(i+1) {
			t.Errorf("expected one Close per guest stream, got %d for %d", got, i+1)
		}
		assertClosed(t, port)
	}
}

type silentStream struct {
	io.ReadCloser
	io.Writer
}

func (silentStream) CloseWrite() error { return nil }

func TestForwardReplyLimit(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		client := silentStream{io.NopCloser(strings.NewReader("")), io.Discard}
		reader, writer := io.Pipe()
		defer writer.Close()
		m := monitor{peer: guestPeer{dial: func(context.Context, uint16) (Stream, error) { return silentStream{reader, io.Discard}, nil }}}
		done := make(chan struct{})
		go func() { m.forward(t.Context(), client, 3000); close(done) }()
		synctest.Wait()
		time.Sleep(9 * time.Second)
		select {
		case <-done:
			t.Fatal("closed before the ten-second reply window")
		default:
		}
		time.Sleep(time.Second)
		synctest.Wait()
		select {
		case <-done:
		default:
			t.Error("silent guest kept a half-closed client past ten seconds")
		}
	})
}

func TestForwardHalfClose(t *testing.T) {
	service, _ := localService(t)
	port, unused := freePort(t), freePort(t)
	approved := []uint16{port, unused}
	gateway := openGateway(t, Policy{Default: "deny", Forward: approved})
	approved[0] = 0
	peer := guestPeer{
		listeners: func(ctx context.Context, requested []uint16) ([]uint16, error) {
			if !slices.Contains(requested, port) || !slices.Contains(requested, unused) || len(requested) != 2 {
				t.Errorf("unexpected approved ports: %v", requested)
			}
			return []uint16{port}, nil
		},
		dial: func(ctx context.Context, requested uint16) (Stream, error) {
			if requested != port {
				t.Errorf("unexpected forwarded port: %d", requested)
			}
			conn, err := (&net.Dialer{}).DialContext(ctx, "tcp4", service.Addr().String())
			if err != nil {
				return nil, err
			}
			return conn.(*net.TCPConn), nil
		},
	}
	if err := gateway.StartForwarding(peer, func(err error) { t.Error(err) }); err != nil {
		t.Fatal(err)
	}
	assertClosed(t, unused)
	client, err := net.DialTimeout("tcp4", fmt.Sprintf("127.0.0.1:%d", port), time.Second)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	deadline := time.Now().Add(4 * time.Second)
	if err := client.SetDeadline(deadline); err != nil {
		t.Fatal(err)
	}
	if err := service.SetDeadline(deadline); err != nil {
		t.Fatal(err)
	}
	server, err := service.AcceptTCP()
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	if err := server.SetDeadline(deadline); err != nil {
		t.Fatal(err)
	}
	if _, err := server.Write([]byte("hello")); err != nil {
		t.Fatal(err)
	}
	greeting := make([]byte, 5)
	if _, err := io.ReadFull(client, greeting); err != nil || string(greeting) != "hello" {
		t.Fatalf("expected service greeting, got %q: %v", greeting, err)
	}
	payload := bytes.Repeat([]byte{0, 1, 2, 255}, 32768)
	if _, err := client.Write(payload); err != nil {
		t.Fatal(err)
	}
	if err := client.(*net.TCPConn).CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if got, err := io.ReadAll(server); err != nil || !bytes.Equal(got, payload) {
		t.Fatalf("request after EOF: %d bytes: %v", len(got), err)
	}
	slices.Reverse(payload)
	if _, err := server.Write(payload); err != nil {
		t.Fatal(err)
	}
	if err := server.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if got, err := io.ReadAll(client); err != nil || !bytes.Equal(got, payload) {
		t.Fatalf("response after EOF: %d bytes: %v", len(got), err)
	}
	if err := gateway.Close(); err != nil {
		t.Fatal(err)
	}
	assertClosed(t, port)
}
