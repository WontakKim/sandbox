package network

import (
	"bytes"
	"encoding/binary"
	"encoding/hex"
	"errors"
	"io"
	"net"
	"os"
	"syscall"
	"testing"
	"time"

	"github.com/google/gopacket"
	"github.com/google/gopacket/layers"
	"github.com/miekg/dns"
	"golang.org/x/sys/unix"
)

func openGateway(t *testing.T, p Policy) *Gateway {
	t.Helper()
	gateway, err := Open(p)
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

func attachment(t *testing.T, gateway *Gateway) net.Conn {
	t.Helper()
	file := gateway.Attachment()
	kind, err := unix.GetsockoptInt(int(file.Fd()), unix.SOL_SOCKET, unix.SO_TYPE)
	if err != nil || kind != unix.SOCK_DGRAM {
		t.Fatalf("expected datagram attachment, got %d, %v", kind, err)
	}
	if addr, err := unix.Getpeername(int(file.Fd())); err != nil {
		t.Fatal(err)
	} else if _, ok := addr.(*unix.SockaddrUnix); !ok {
		t.Fatalf("not a UNIX socket pair: %T", addr)
	}
	guest, err := net.FileConn(file)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { guest.Close() })
	if err := guest.SetDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	return guest
}

func sendFrame(t *testing.T, guest net.Conn, frame []byte) {
	t.Helper()
	if n, err := guest.Write(frame); err != nil || n != len(frame) {
		t.Fatalf("sent %d of %d: %v", n, len(frame), err)
	}
}

func readFrame(t *testing.T, guest net.Conn) []byte {
	t.Helper()
	frame := make([]byte, 2048)
	n, err := guest.Read(frame)
	if err != nil {
		t.Fatal(err)
	}
	return frame[:n]
}

func exchange(t *testing.T, guest net.Conn, frame []byte) []byte {
	t.Helper()
	sendFrame(t, guest, frame)
	return readFrame(t, guest)
}

func resolveGateway(t *testing.T, guest net.Conn) {
	t.Helper()
	request, _ := hex.DecodeString("ffffffffffff0200000000020806" + "0001080006040001" + "020000000002c0a87f02" + "000000000000c0a87f01")
	want, _ := hex.DecodeString("0200000000020200000000010806" + "0001080006040002" + "020000000001c0a87f01" + "020000000002c0a87f02")
	if got := exchange(t, guest, request); !bytes.HasPrefix(got, want) {
		t.Fatalf("incorrect ARP reply: %x", got)
	}
}

func TestGatewayAttachment(t *testing.T) {
	gateway := openGateway(t, Policy{Default: "deny"})
	guest := attachment(t, gateway)
	for _, bad := range [][]byte{{0}, {42, 0}, {0xff, 0xff}, make([]byte, 1515)} {
		sendFrame(t, guest, bad)
	}
	resolveGateway(t, guest)
	if err := gateway.Close(); err != nil {
		t.Fatal(err)
	}
	select {
	case <-gateway.Done():
		if err := gateway.Err(); err != nil {
			t.Fatal(err)
		}
	default:
		t.Fatal("gateway did not stop before Close returned")
	}
	if _, err := gateway.Attachment().Stat(); err == nil {
		t.Error("attachment still open after gateway shutdown")
	}
}

func tcpReply(t *testing.T, frame []byte, port int) *layers.TCP {
	t.Helper()
	packet := gopacket.NewPacket(frame, layers.LayerTypeEthernet, gopacket.Default)
	tcp, ok := packet.Layer(layers.LayerTypeTCP).(*layers.TCP)
	if !ok || tcp.SrcPort != layers.TCPPort(port) || tcp.DstPort != 12345 || tcp.RST {
		t.Fatalf("expected TCP response from port %d: %x", port, frame)
	}
	return tcp
}

func sendTCP(t *testing.T, guest net.Conn, host string, port int, data []byte) *layers.TCP {
	t.Helper()
	reply := tcpReply(t, exchange(t, guest, syn(t, host, port)), port)
	if !reply.SYN || !reply.ACK || reply.Ack != 1 {
		t.Fatalf("expected SYN-ACK, got %v", reply)
	}
	request := &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), Seq: 1, Ack: reply.Seq + 1, ACK: true, PSH: true, Window: 4096, DataOffset: 5}
	request.Payload = data
	sendFrame(t, guest, tcpFrame(t, guestIPv4(host, layers.IPProtocolTCP), request))
	return request
}

func TestGatewayDNS(t *testing.T) {
	const gateway = "192.168.127.1"
	query := new(dns.Msg).SetQuestion("localhost.", dns.TypeA)
	wire, err := query.Pack()
	if err != nil {
		t.Fatal(err)
	}
	checkAnswer := func(t *testing.T, data []byte) {
		t.Helper()
		var reply dns.Msg
		if err := reply.Unpack(data); err != nil || reply.Id != query.Id || !reply.Response || len(reply.Answer) == 0 {
			t.Fatalf("bad DNS reply: %v %v", err, &reply)
		}
		if a, ok := reply.Answer[0].(*dns.A); !ok || !a.A.IsLoopback() {
			t.Fatalf("localhost did not resolve to loopback: %v", reply.Answer)
		}
	}
	for _, p := range []Policy{{Default: "allow"}, {Default: "deny", Rules: []Rule{{"allow", gateway}}}} {
		t.Run(p.Default, func(t *testing.T) {
			guest := attachment(t, openGateway(t, p))
			resolveGateway(t, guest)
			frame := exchange(t, guest, datagram(t, gateway, 53, wire))
			packet := gopacket.NewPacket(frame, layers.LayerTypeEthernet, gopacket.Default)
			udp, ok := packet.Layer(layers.LayerTypeUDP).(*layers.UDP)
			if !ok || udp.SrcPort != 53 || udp.DstPort != 12345 {
				t.Fatalf("expected UDP DNS reply: %x", frame)
			}
			checkAnswer(t, udp.Payload)
			sendTCP(t, guest, gateway, 53, append(binary.BigEndian.AppendUint16(nil, uint16(len(wire))), wire...))
			var response []byte
			for len(response) < 2 || len(response) < 2+int(binary.BigEndian.Uint16(response)) {
				reply := tcpReply(t, readFrame(t, guest), 53)
				response = append(response, reply.Payload...)
				if reply.FIN {
					break
				}
			}
			if len(response) < 2 || int(binary.BigEndian.Uint16(response)) != len(response)-2 {
				t.Fatalf("bad TCP DNS length: %x", response)
			}
			checkAnswer(t, response[2:])
		})
	}
}

func TestGatewayDenied(t *testing.T) {
	guest := attachment(t, openGateway(t, Policy{Default: "deny", Reverse: []uint16{2345}}))
	resolveGateway(t, guest)
	wire, err := new(dns.Msg).SetQuestion("localhost.", dns.TypeA).Pack()
	if err != nil {
		t.Fatal(err)
	}
	sendFrame(t, guest, datagram(t, "192.168.127.1", 53, wire))
	sendFrame(t, guest, syn(t, "192.168.127.1", 53))
	sendFrame(t, guest, syn(t, "192.168.127.1", 2346))
	assertSilent(t, guest)
}

func assertSilent(t *testing.T, guest net.Conn) {
	t.Helper()
	if err := guest.SetReadDeadline(time.Now().Add(250 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if _, err := guest.Read(make([]byte, 2048)); !errors.Is(err, os.ErrDeadlineExceeded) {
		t.Fatalf("expected no reply, got %v", err)
	}
	if err := guest.SetReadDeadline(time.Now().Add(5 * time.Second)); err != nil {
		t.Fatal(err)
	}
	resolveGateway(t, guest)
}

func localService(t *testing.T) (*net.TCPListener, uint16) {
	t.Helper()
	listener, err := net.ListenTCP("tcp4", &net.TCPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { listener.Close() })
	return listener, uint16(listener.Addr().(*net.TCPAddr).Port)
}

func TestGatewayReverse(t *testing.T) {
	for _, name := range []string{"gateway shutdown", "guest half-close"} {
		t.Run(name, func(t *testing.T) {
			listener, port := localService(t)
			input := Policy{Default: "deny", Reverse: []uint16{port}}
			gateway := openGateway(t, input)
			input.Reverse[0] = 0
			checkTCPRelay(t, gateway, listener, "192.168.127.1", int(port), name == "guest half-close")
		})
	}
}

func checkTCPRelay(t *testing.T, gateway *Gateway, listener *net.TCPListener, destination string, port int, halfClose bool) {
	t.Helper()
	guest := attachment(t, gateway)
	resolveGateway(t, guest)
	request := sendTCP(t, guest, destination, port, []byte("\x00request\xff"))
	ack := tcpReply(t, readFrame(t, guest), port)
	if !ack.ACK || ack.Ack != 1+uint32(len(request.Payload)) {
		t.Fatalf("expected request acknowledgement, got %v", ack)
	}
	deadline := time.Now().Add(3 * time.Second)
	if err := listener.SetDeadline(deadline); err != nil {
		t.Fatal(err)
	}
	host, err := listener.AcceptTCP()
	if err != nil {
		t.Fatal(err)
	}
	defer host.Close()
	if err := host.SetDeadline(deadline); err != nil {
		t.Fatal(err)
	}
	got := make([]byte, len(request.Payload))
	if _, err := io.ReadFull(host, got); err != nil || !bytes.Equal(got, request.Payload) {
		t.Fatalf("wrong service request: %q, %v", got, err)
	}
	if halfClose {
		finish := &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), Seq: ack.Ack, Ack: request.Ack, ACK: true, FIN: true, Window: 4096, DataOffset: 5}
		sendFrame(t, guest, tcpFrame(t, guestIPv4(destination, layers.IPProtocolTCP), finish))
		if _, err := host.Read(got); !errors.Is(err, io.EOF) {
			t.Fatalf("expected guest FIN before service response: %v", err)
		}
	}
	if _, err := host.Write([]byte("!")); err != nil {
		t.Fatal(err)
	}
	for {
		response := tcpReply(t, readFrame(t, guest), port)
		if len(response.Payload) == 0 && !response.FIN {
			continue
		}
		if response.Seq != request.Ack || string(response.Payload) != "!" {
			t.Fatalf("expected service response, got %v", response)
		}
		break
	}
	if err := gateway.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := host.Read(got); !errors.Is(err, io.EOF) && !errors.Is(err, syscall.ECONNRESET) {
		t.Fatalf("service connection still open after gateway shutdown: %v", err)
	}
}

func TestBuilderHasIndependentPolicy(t *testing.T) {
	service, port := localService(t)
	workspace := openGateway(t, Policy{Default: "deny", Reverse: []uint16{port}})
	builder, err := OpenBuilder()
	if err != nil {
		t.Fatal(err)
	}
	defer builder.Close()
	guest := attachment(t, builder)
	resolveGateway(t, guest)
	sendFrame(t, guest, syn(t, "192.168.127.1", int(port)))
	sendFrame(t, guest, syn(t, "127.0.0.1", int(port)))
	assertSilent(t, guest)
	if err := service.SetDeadline(time.Now().Add(100 * time.Millisecond)); err != nil {
		t.Fatal(err)
	}
	if conn, err := service.Accept(); !errors.Is(err, os.ErrDeadlineExceeded) {
		if conn != nil {
			conn.Close()
		}
		t.Fatalf("builder reached host service: %v", err)
	}
	reply := tcpReply(t, exchange(t, guest, syn(t, "192.168.127.1", 53)), 53)
	if !reply.SYN || !reply.ACK {
		t.Fatalf("expected builder DNS handshake, got %v", reply)
	}
	checkTCPRelay(t, workspace, service, "192.168.127.1", int(port), false)
}

func TestGatewayRejectsInvalidPolicy(t *testing.T) {
	for _, p := range []Policy{{}, {Default: "allow", Reverse: []uint16{53}}} {
		if gateway, err := Open(p); err == nil || gateway != nil {
			if gateway != nil {
				gateway.Close()
			}
			t.Errorf("expected gateway startup failure for %+v, got %v", p, err)
		}
	}
}
