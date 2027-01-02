package system

import (
	"context"
	"io"
	"net"
	"slices"
	"testing"
	"time"

	"github.com/mdlayher/vsock"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/guest"
)

func TestOnlyHostVsock(t *testing.T) {
	if !isHost(&vsock.Addr{ContextID: 2}) || isHost(&vsock.Addr{ContextID: 3}) || isHost(&net.TCPAddr{Port: 2}) {
		t.Fatal("vsock peer identity")
	}
	for _, p := range []uint32{0, 22, 7100, 7101, 0xffffffff} {
		if agentAllowed(p) {
			t.Error("unsafe agent port", p)
		}
	}
	if !agentAllowed(7102) {
		t.Fatal("dedicated proxy")
	}
}

type vsockPeer struct {
	net.Conn
	contextID uint32
	isClosed  bool
}

func (p *vsockPeer) RemoteAddr() net.Addr { return &vsock.Addr{ContextID: p.contextID} }

func (p *vsockPeer) Close() error {
	p.isClosed = true
	return nil
}

type queuedListener struct {
	net.Listener
	peers []net.Conn
}

func (l *queuedListener) Accept() (net.Conn, error) {
	if len(l.peers) == 0 {
		return nil, net.ErrClosed
	}
	peer := l.peers[0]
	l.peers = l.peers[1:]
	return peer, nil
}

func TestHostListenerAccept(t *testing.T) {
	rejected := &vsockPeer{contextID: 3}
	host := &vsockPeer{contextID: vsock.Host}
	listener := hostListener{&queuedListener{peers: []net.Conn{rejected, host}}}
	got, err := listener.Accept()
	if err != nil || got == nil || host.isClosed {
		t.Fatalf("expected the open Host connection, got %v, %v", got, err)
	}
	if !rejected.isClosed {
		t.Fatal("non-Host connection left open")
	}
	if err := got.Close(); err != nil || !host.isClosed {
		t.Fatalf("closing the accepted connection did not close the Host peer: %v", err)
	}
}

func TestInventoryListeners(t *testing.T) {
	ports, err := tcpListeners(`  sl local_address rem_address st
 0: 0100007F:0BB8 00000000:0000 0A
 1: 00000000:C000 00000000:0000 0A
 2: 0100007F:0BB9 0100007F:E100 01
 3: 027FA8C0:1F90 00000000:0000 0A
`)
	if err != nil || !slices.Equal(ports, []uint32{3000, 49152}) {
		t.Fatal(ports, err)
	}
}

type forwardStream struct {
	guest.Guest_ForwardServer
	ctx    context.Context
	frames []*guest.ForwardRequest
	reply  []byte
}

func (s *forwardStream) Context() context.Context { return s.ctx }

func (s *forwardStream) Recv() (*guest.ForwardRequest, error) {
	if len(s.frames) == 0 {
		return nil, io.EOF
	}
	f := s.frames[0]
	s.frames = s.frames[1:]
	return f, nil
}

func (s *forwardStream) Send(r *guest.ForwardReply) error {
	s.reply = append(s.reply, r.Data...)
	return nil
}

func TestForwardHalfClose(t *testing.T) {
	listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	ctx, cancel := context.WithTimeout(t.Context(), 3*time.Second)
	defer cancel()
	port := uint32(listener.Addr().(*net.TCPAddr).Port)
	stream := func() *forwardStream {
		return &forwardStream{ctx: ctx, frames: []*guest.ForwardRequest{{Frame: &guest.ForwardRequest_Port{Port: port}}, {Frame: &guest.ForwardRequest_Data{Data: []byte("ping")}}}}
	}
	s := newService(guest.Mode_RUNTIME, &fakeMachine{})
	if err := s.Forward(stream()); status.Code(err) != codes.PermissionDenied {
		t.Fatal(err)
	}
	s.network = &guest.Network{Forward: []uint32{port}}
	go func() {
		c, err := listener.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		data, err := io.ReadAll(c)
		if err == nil && string(data) == "ping" {
			c.Write([]byte("pong"))
		}
	}()
	f := stream()
	if err := s.Forward(f); err != nil || string(f.reply) != "pong" {
		t.Fatalf("%q: %v", f.reply, err)
	}
}

func TestAgentReplyAfterHalfClose(t *testing.T) {
	pair := func() (*net.TCPConn, *net.TCPConn) {
		t.Helper()
		l, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
		if err != nil {
			t.Fatal(err)
		}
		defer l.Close()
		a, err := net.DialTCP("tcp4", nil, l.Addr().(*net.TCPAddr))
		if err != nil {
			t.Fatal(err)
		}
		b, err := l.AcceptTCP()
		if err != nil {
			t.Fatal(err)
		}
		for _, c := range []*net.TCPConn{a, b} {
			if err := c.SetDeadline(time.Now().Add(2 * time.Second)); err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { c.Close() })
		}
		return a, b
	}
	client, in := pair()
	out, agent := pair()
	done := make(chan error, 1)
	go func() { done <- bridge(t.Context(), in, out) }()
	if _, err := client.Write([]byte("request")); err != nil {
		t.Fatal(err)
	}
	if err := client.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if b, err := io.ReadAll(agent); err != nil || string(b) != "request" {
		t.Fatalf("%q: %v", b, err)
	}
	if _, err := agent.Write([]byte("response")); err != nil {
		t.Fatal(err)
	}
	if err := agent.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	if b, err := io.ReadAll(client); err != nil || string(b) != "response" {
		t.Fatalf("%q: %v", b, err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}
