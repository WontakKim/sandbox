package main

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"os"
	"testing"
	"time"

	"github.com/google/gopacket"
	"github.com/google/gopacket/layers"
	"github.com/miekg/dns"
)

func serveGuest(t *testing.T, policy *egressPolicy) net.Conn {
	t.Helper()
	host, guest := net.Pipe()
	if err := guest.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() { done <- serveGateway(host, io.Discard, policy) }()
	t.Cleanup(func() {
		guest.Close()
		select {
		case err := <-done:
			if err != nil {
				t.Error(err)
			}
		case <-time.After(5 * time.Second):
			t.Error("gateway did not exit on EOF")
		}
	})
	return guest
}

func encodeFrame(frame []byte) []byte {
	return append(binary.LittleEndian.AppendUint16(nil, uint16(len(frame))), frame...)
}

func exchange(t *testing.T, guest net.Conn, frame []byte) []byte {
	t.Helper()
	if _, err := guest.Write(encodeFrame(frame)); err != nil {
		t.Fatal(err)
	}
	var size uint16
	if err := binary.Read(guest, binary.LittleEndian, &size); err != nil {
		t.Fatal(err)
	}
	reply := make([]byte, size)
	if _, err := io.ReadFull(guest, reply); err != nil {
		t.Fatal(err)
	}
	return reply
}

func resolveGateway(t *testing.T, guest net.Conn) {
	t.Helper()
	request, _ := hex.DecodeString("ffffffffffff0200000000020806" + "0001080006040001" + "020000000002c0a87f02" + "000000000000c0a87f01")
	want, _ := hex.DecodeString("0200000000020200000000010806" + "0001080006040002" + "020000000001c0a87f01" + "020000000002c0a87f02")
	if got := exchange(t, guest, request); !bytes.HasPrefix(got, want) {
		t.Fatalf("incorrect ARP reply: %x", got)
	}
}

func TestRejectedFrameLength(t *testing.T) {
	oversized := encodeFrame(make([]byte, 1515))
	for _, input := range [][]byte{{0, 0}, {0xff, 0xff}, {42, 0}, {42}, oversized} {
		host, guest := net.Pipe()
		guest.SetDeadline(time.Now().Add(5 * time.Second))
		go func() {
			guest.Write(input)
			guest.Close()
		}()
		err := serveGateway(host, io.Discard, nil)
		host.Close()
		if err == nil {
			t.Errorf("accepted malformed framing %x as clean EOF", input)
		}
	}
}

func TestGatewayARP(t *testing.T) {
	resolveGateway(t, serveGuest(t, nil))
}

func guestIPv4(host string, protocol layers.IPProtocol) *layers.IPv4 {
	return &layers.IPv4{Version: 4, TTL: 64, Protocol: protocol, SrcIP: net.IPv4(192, 168, 127, 2), DstIP: net.ParseIP(host)}
}

func datagram(t *testing.T, host string, port int, data []byte) []byte {
	t.Helper()
	return udpFrame(t, guestIPv4(host, layers.IPProtocolUDP), port, data)
}

func udpFrame(t *testing.T, ip *layers.IPv4, port int, data []byte) []byte {
	t.Helper()
	udp := &layers.UDP{SrcPort: 12345, DstPort: layers.UDPPort(port)}
	if err := udp.SetNetworkLayerForChecksum(ip); err != nil {
		t.Fatal(err)
	}
	buf := gopacket.NewSerializeBuffer()
	options := gopacket.SerializeOptions{FixLengths: true, ComputeChecksums: true}
	if err := gopacket.SerializeLayers(buf, options, ip, udp, gopacket.Payload(data)); err != nil {
		t.Fatal(err)
	}
	ethernet, _ := hex.DecodeString("0200000000010200000000020800")
	return append(ethernet, buf.Bytes()...)
}

func TestHostCanary(t *testing.T) {
	checkHostCanary(t, net.IPv4(127, 0, 0, 1))
	addresses, err := net.InterfaceAddrs()
	if err != nil {
		t.Fatal(err)
	}
	for _, addr := range addresses {
		ip := addr.(*net.IPNet).IP
		if ip.To4() != nil && ip.IsGlobalUnicast() {
			checkHostCanary(t, ip)
			break
		}
	}
}

func checkHostCanary(t *testing.T, ip net.IP) {
	t.Helper()
	canary, err := net.ListenUDP("udp4", &net.UDPAddr{IP: ip})
	if err != nil {
		t.Fatal(err)
	}
	defer canary.Close()
	addr := canary.LocalAddr().(*net.UDPAddr)
	frame := encodeFrame(datagram(t, addr.IP.String(), addr.Port, []byte("canary")))
	checkFilteredStream(t, frame)

	// A direct link read cannot detect serveGateway bypassing the filter.
	guest := serveGuest(t, nil)
	resolveGateway(t, guest)
	if _, err := guest.Write(frame); err != nil {
		t.Fatal(err)
	}
	resolveGateway(t, guest)
	if err := canary.SetReadDeadline(time.Now().Add(250 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if _, _, err := canary.ReadFromUDP(make([]byte, 64)); err == nil {
		t.Fatalf("gateway delivered a datagram to %s", addr)
	} else if !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatal(err)
	}
}

func checkFilteredStream(t *testing.T, forbidden []byte) {
	t.Helper()
	sentinel := encodeFrame(datagram(t, "192.168.127.1", 53, []byte("sentinel")))
	host, guest := net.Pipe()
	defer host.Close()
	if err := guest.SetWriteDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	done := make(chan error, 1)
	go func() {
		_, err := guest.Write(append(forbidden, sentinel...))
		guest.Close()
		done <- err
	}()
	got, err := io.ReadAll(&guestLink{Conn: host, interfaceAddrs: net.InterfaceAddrs})
	if err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, sentinel) {
		t.Fatalf("expected only the permitted frame %x, got %x", sentinel, got)
	}
}

func TestGatewayDNS(t *testing.T) {
	checkGatewayDNS(t, serveGuest(t, nil))
}

func TestGatewayPolicy(t *testing.T) {
	checkGatewayDNS(t, serveGuest(t, mustReadPolicy(t, `{"default":"deny","rules":[{"allow":"192.168.127.1"}]}`)))

	guest := serveGuest(t, mustReadPolicy(t, `{"default":"deny","rules":[]}`))
	resolveGateway(t, guest)
	wire, err := new(dns.Msg).SetQuestion("localhost.", dns.TypeA).Pack()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := guest.Write(encodeFrame(datagram(t, "192.168.127.1", 53, wire))); err != nil {
		t.Fatal(err)
	}
	if err := guest.SetReadDeadline(time.Now().Add(250 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if _, err := guest.Read(make([]byte, 1)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("expected no reply to denied DNS request, got %v", err)
	}
	if err := guest.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	resolveGateway(t, guest)
}

func checkGatewayDNS(t *testing.T, guest net.Conn) {
	t.Helper()
	resolveGateway(t, guest)
	query := new(dns.Msg).SetQuestion("localhost.", dns.TypeA)
	wire, err := query.Pack()
	if err != nil {
		t.Fatal(err)
	}
	frame := exchange(t, guest, datagram(t, "192.168.127.1", 53, wire))
	packet := gopacket.NewPacket(frame, layers.LayerTypeEthernet, gopacket.Default)
	udp, ok := packet.Layer(layers.LayerTypeUDP).(*layers.UDP)
	if !ok || udp.SrcPort != 53 || udp.DstPort != 12345 {
		t.Fatalf("expected UDP DNS reply: %x", frame)
	}
	var reply dns.Msg
	if err := reply.Unpack(udp.Payload); err != nil || reply.Id != query.Id || !reply.Response || len(reply.Answer) == 0 {
		t.Fatalf("bad DNS reply: %v %v", err, &reply)
	}
	if a, ok := reply.Answer[0].(*dns.A); !ok || !a.A.IsLoopback() {
		t.Fatalf("localhost did not resolve to loopback: %v", reply.Answer)
	}
}
