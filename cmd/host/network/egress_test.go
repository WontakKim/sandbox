package network

import (
	"context"
	"errors"
	"io"
	"net"
	"os"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/gopacket"
	"github.com/google/gopacket/layers"
)

// The dial boundary maps one simulated remote endpoint to a private fixture.
// No other destination can leave the test.
func simulatedNetwork(t *testing.T, protocol, service string, assigned *atomic.Bool) *Gateway {
	t.Helper()
	dial := func(ctx context.Context, network, address string) (net.Conn, error) {
		if network != protocol || address != "198.51.100.23:443" {
			t.Errorf("unexpected outbound dial: %s %s", network, address)
			return nil, errors.New("no external network")
		}
		return (&net.Dialer{}).DialContext(ctx, protocol, service)
	}
	interfaces := func() ([]net.Addr, error) {
		ip := net.IPv4(198, 51, 100, 5)
		if assigned.Load() {
			ip = net.IPv4(198, 51, 100, 23)
		}
		return []net.Addr{&net.IPNet{IP: ip, Mask: net.CIDRMask(24, 32)}}, nil
	}
	p := Policy{Default: "deny", Rules: []Rule{{"allow", "198.51.100.23"}}}
	gateway, err := open(p, interfaces, dial)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := gateway.Close(); err != nil {
			t.Error(err)
		}
	})
	return gateway
}

func TestOutboundTCP(t *testing.T) {
	listener, _ := localService(t)
	var assigned atomic.Bool
	gateway := simulatedNetwork(t, "tcp4", listener.Addr().String(), &assigned)
	guest := attachment(t, gateway)
	resolveGateway(t, guest)
	assigned.Store(true)
	sendFrame(t, guest, syn(t, "198.51.100.23", 443))
	sendFrame(t, guest, syn(t, "198.51.100.24", 443))
	assertSilent(t, guest)
	if err := listener.SetDeadline(time.Now().Add(100 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if conn, err := listener.Accept(); !errors.Is(err, os.ErrDeadlineExceeded) {
		if conn != nil {
			conn.Close()
		}
		t.Fatalf("expected no connection to assigned address, got %v", err)
	}
	assigned.Store(false)
	checkTCPRelay(t, gateway, listener, "198.51.100.23", 443, true)
}

func TestCloseDuringHandshake(t *testing.T) {
	listener, _ := localService(t)
	var assigned atomic.Bool
	gateway := simulatedNetwork(t, "tcp4", listener.Addr().String(), &assigned)
	guest := attachment(t, gateway)
	resolveGateway(t, guest)
	reply := tcpReply(t, exchange(t, guest, syn(t, "198.51.100.23", 443)), 443)
	if !reply.SYN || !reply.ACK {
		t.Fatalf("expected SYN-ACK, got %v", reply)
	}
	if err := listener.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	peer, err := listener.AcceptTCP()
	if err != nil {
		t.Fatal(err)
	}
	defer peer.Close()
	if err := peer.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if err := gateway.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := peer.Read(make([]byte, 1)); !errors.Is(err, io.EOF) {
		t.Fatalf("service still connected before guest ACK: %v", err)
	}
}

func TestCloseDrainsDial(t *testing.T) {
	started := make(chan struct{})
	release := make(chan struct{})
	dial := func(ctx context.Context, network, address string) (net.Conn, error) {
		close(started)
		<-ctx.Done()
		<-release
		return nil, ctx.Err()
	}
	interfaces := func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}
	gateway, err := open(Policy{Default: "allow"}, interfaces, dial)
	if err != nil {
		t.Fatal(err)
	}
	guest := attachment(t, gateway)
	resolveGateway(t, guest)
	sendFrame(t, guest, syn(t, "198.51.100.23", 443))
	select {
	case <-started:
	case <-time.After(time.Second):
		close(release)
		gateway.Close()
		t.Fatal("no dial")
	}
	done := make(chan error, 1)
	go func() { done <- gateway.Close() }()
	select {
	case <-gateway.Done():
	case <-time.After(time.Second):
		close(release)
		t.Fatal("gateway shutdown did not cancel connections")
	}
	select {
	case err := <-done:
		close(release)
		t.Fatalf("gateway returned with a dial still in flight: %v", err)
	case <-time.After(100 * time.Millisecond):
		close(release)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("gateway did not drain cancelled dial")
	}
}

func TestOutboundUDP(t *testing.T) {
	service := localDatagramService(t)
	var assigned atomic.Bool
	gateway := simulatedNetwork(t, "udp4", service.LocalAddr().String(), &assigned)
	guest := attachment(t, gateway)
	resolveGateway(t, guest)
	frame := datagram(t, "198.51.100.23", 443, []byte("request"))
	sendFrame(t, guest, frame)
	if err := service.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	var data [64]byte
	n, client, err := service.ReadFromUDP(data[:])
	if err != nil || string(data[:n]) != "request" {
		t.Fatalf("wrong UDP request: %q, %v", data[:n], err)
	}
	if _, err := service.WriteToUDP([]byte("reply"), client); err != nil {
		t.Fatal(err)
	}
	packet := gopacket.NewPacket(readFrame(t, guest), layers.LayerTypeEthernet, gopacket.Default)
	ip, ok := packet.Layer(layers.LayerTypeIPv4).(*layers.IPv4)
	if !ok || ip.SrcIP.String() != "198.51.100.23" {
		t.Fatalf("wrong UDP source: %v", packet)
	}
	udp, ok := packet.Layer(layers.LayerTypeUDP).(*layers.UDP)
	if !ok || udp.SrcPort != 443 || udp.DstPort != 12345 || string(udp.Payload) != "reply" {
		t.Fatalf("wrong UDP reply: %v", packet)
	}
	assigned.Store(true)
	sendFrame(t, guest, frame)
	sendFrame(t, guest, datagram(t, "198.51.100.24", 443, []byte("denied")))
	resolveGateway(t, guest)
	assertNoDatagram(t, service)
}

func TestHostCanary(t *testing.T) {
	service := localDatagramService(t)
	addr := service.LocalAddr().(*net.UDPAddr)
	guest := attachment(t, openGateway(t, Policy{Default: "allow"}))
	resolveGateway(t, guest)
	sendFrame(t, guest, datagram(t, addr.IP.String(), addr.Port, []byte("canary")))
	resolveGateway(t, guest)
	assertNoDatagram(t, service)
}

func localDatagramService(t *testing.T) *net.UDPConn {
	t.Helper()
	service, err := net.ListenUDP("udp4", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { service.Close() })
	return service
}

func assertNoDatagram(t *testing.T, service *net.UDPConn) {
	t.Helper()
	if err := service.SetReadDeadline(time.Now().Add(250 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := service.ReadFromUDP(make([]byte, 64)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("expected no datagram, got %v", err)
	}
}
