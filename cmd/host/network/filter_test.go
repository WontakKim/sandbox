package network

import (
	"bytes"
	"encoding/hex"
	"errors"
	"net"
	"testing"

	"github.com/google/gopacket"
	"github.com/google/gopacket/layers"
)

func syn(t *testing.T, host string, port int) []byte {
	t.Helper()
	ip := guestIPv4(host, layers.IPProtocolTCP)
	return tcpFrame(t, ip, &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), DataOffset: 5, SYN: true})
}

func tcpFrame(t *testing.T, ip *layers.IPv4, tcp *layers.TCP) []byte {
	t.Helper()
	if err := tcp.SetNetworkLayerForChecksum(ip); err != nil {
		t.Fatal(err)
	}
	buf := gopacket.NewSerializeBuffer()
	// Preserve the advertised TCP data offset while fixing the outer IPv4 length.
	if err := gopacket.SerializeLayers(buf, gopacket.SerializeOptions{ComputeChecksums: true}, tcp, gopacket.Payload(tcp.Payload)); err != nil {
		t.Fatal(err)
	}
	if err := ip.SerializeTo(buf, gopacket.SerializeOptions{FixLengths: true, ComputeChecksums: true}); err != nil {
		t.Fatal(err)
	}
	ethernet := []byte{2, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 2, 8, 0}
	return append(ethernet, buf.Bytes()...)
}

func newFilter(t *testing.T, input Policy) filter {
	t.Helper()
	p, err := input.compile()
	if err != nil {
		t.Fatal(err)
	}
	return filter{policy: p, interfaceAddrs: func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}}
}

func TestPolicyFrames(t *testing.T) {
	const gateway, remote, other = "192.168.127.1", "198.51.100.23", "198.51.100.24"
	for _, tc := range []struct {
		action                            string
		rules                             []Rule
		allowDNS, allowRemote, allowOther bool
	}{
		{"deny", nil, false, false, false},
		{"allow", nil, true, true, true},
		{"deny", []Rule{{"deny", other}, {"allow", remote}}, false, true, false},
		{"allow", []Rule{{"deny", remote}}, true, false, true},
		{"deny", []Rule{{"allow", gateway}, {"allow", "203.0.113.5"}}, true, false, false},
		{"allow", []Rule{{"deny", gateway}}, false, true, true},
	} {
		link := newFilter(t, Policy{Default: tc.action, Rules: tc.rules, Reverse: []uint16{1024, 65535}})
		check := func(host string, port int, wantTCP, wantUDP bool) {
			t.Helper()
			ack := tcpFrame(t, guestIPv4(host, layers.IPProtocolTCP), &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), DataOffset: 5, ACK: true})
			if link.allows(syn(t, host, port)) != wantTCP || link.allows(ack) != wantTCP || link.allows(datagram(t, host, port, nil)) != wantUDP {
				t.Errorf("%+v: expected %s:%d TCP=%v UDP=%v", tc, host, port, wantTCP, wantUDP)
			}
		}
		check(gateway, 53, tc.allowDNS, tc.allowDNS)
		check(gateway, 443, false, false)
		check(gateway, 1024, true, false)
		check(gateway, 1025, false, false)
		check(gateway, 65535, true, false)
		for _, port := range []int{53, 443, 1024} {
			check(remote, port, tc.allowRemote, tc.allowRemote)
			check(other, port, tc.allowOther, tc.allowOther)
		}
		for _, host := range []string{"127.0.0.1", "192.168.127.2", "203.0.113.5"} {
			for _, port := range []int{443, 1024} {
				if link.allows(syn(t, host, port)) || link.allows(datagram(t, host, port, nil)) {
					t.Errorf("%+v: bypassed exclusion for %s:%d", tc, host, port)
				}
			}
		}
	}
}

func TestOnlyDNSOnPrivateLink(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	for _, tc := range []struct {
		host string
		port int
		want bool
	}{
		{"192.168.127.1", 53, true},
		{"192.168.127.1", 80, false},
		{"192.168.127.1", 22, false},
		{"192.168.127.2", 53, false},
		{"192.168.127.254", 443, false},
		{"203.0.113.5", 53, false},
		{"198.51.100.23", 443, true},
		{"198.51.100.23", 0, false},
	} {
		if link.allows(datagram(t, tc.host, tc.port, nil)) != tc.want || link.allows(syn(t, tc.host, tc.port)) != tc.want {
			t.Errorf("want TCP and UDP to %s:%d allowed=%v", tc.host, tc.port, tc.want)
		}
	}
	if link.allows(datagram(t, "198.51.100.23", 67, nil)) {
		t.Error("allowed guest access to the wildcard DHCP service")
	}
}

func TestFixedEthernetPeers(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	reply, _ := hex.DecodeString("02000000000102000000000208060001080006040002020000000002c0a87f02020000000001c0a87f01")
	if !link.allows(reply) {
		t.Fatal("denied guest ARP reply")
	}
	for _, index := range []int{5, 11, 18, 21, 27, 31, 37, 41} {
		spoofed := bytes.Clone(reply)
		spoofed[index] ^= 8
		if link.allows(spoofed) {
			t.Errorf("allowed altered ARP frame at offset %d", index)
		}
	}
	packet := datagram(t, "192.168.127.1", 53, nil)
	for _, index := range []int{5, 11} {
		spoofed := bytes.Clone(packet)
		spoofed[index] ^= 8
		if link.allows(spoofed) {
			t.Errorf("allowed spoofed peer at offset %d", index)
		}
	}
	ip := guestIPv4("192.168.127.1", layers.IPProtocolUDP)
	ip.SrcIP = net.IPv4(192, 168, 127, 10)
	if link.allows(udpFrame(t, ip, 53, nil)) {
		t.Error("allowed spoofed guest IP")
	}
}

func TestMalformedFrames(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	udp := datagram(t, "192.168.127.1", 53, []byte("abcd"))
	tcp := syn(t, "192.168.127.1", 53)
	for _, valid := range [][]byte{udp, tcp} {
		if !link.allows(valid) {
			t.Fatalf("denied valid frame %x", valid)
		}
		for n := range len(valid) {
			if link.allows(valid[:n]) {
				t.Errorf("allowed truncated frame with %d bytes", n)
			}
		}
		if link.allows(append(bytes.Clone(valid), 1)) {
			t.Error("allowed trailing octet")
		}
	}
	for name, mutate := range map[string]func(*layers.IPv4){
		"IPv4 options":    func(ip *layers.IPv4) { ip.Options = []layers.IPv4Option{{OptionType: 1}} },
		"more fragments":  func(ip *layers.IPv4) { ip.Flags = layers.IPv4MoreFragments },
		"fragment offset": func(ip *layers.IPv4) { ip.FragOffset = 1 },
	} {
		ip := guestIPv4("192.168.127.1", layers.IPProtocolUDP)
		mutate(ip)
		if link.allows(udpFrame(t, ip, 53, nil)) {
			t.Errorf("allowed %s", name)
		}
	}
	withoutChecksum := bytes.Clone(udp)
	clear(withoutChecksum[40:42])
	if !link.allows(withoutChecksum) {
		t.Fatal("denied IPv4 UDP with omitted checksum")
	}
	ipv6 := bytes.Clone(udp)
	ipv6[13] = 0xdd
	for name, tc := range map[string]struct {
		frame []byte
		index int
		value byte
	}{
		"IPv6":             {ipv6, 12, 0x86},
		"VLAN":             {udp, 12, 0x81},
		"bad IP checksum":  {tcp, 18, 1},
		"bad UDP checksum": {udp, 42, 0},
		"bad TCP checksum": {tcp, 39, 1},
		"short UDP length": {withoutChecksum, 39, 8},
		"long UDP length":  {withoutChecksum, 39, 13},
	} {
		bad := bytes.Clone(tc.frame)
		bad[tc.index] = tc.value
		if link.allows(bad) {
			t.Errorf("allowed %s", name)
		}
	}
}

func TestInvalidDialRequestsWithValidChecksums(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	ip := guestIPv4("192.168.127.1", layers.IPProtocolTCP)
	syn := &layers.TCP{SrcPort: 12345, DstPort: 53, DataOffset: 5, SYN: true}
	if !link.allows(tcpFrame(t, ip, syn)) {
		t.Fatal("denied valid SYN")
	}
	for _, mutate := range []func(*layers.IPv4, *layers.TCP){
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.FragOffset = 1 },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.Flags = layers.IPv4MoreFragments },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.SrcIP = net.IPv4(192, 168, 127, 3) },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.TTL = 0 },
		func(ip *layers.IPv4, tcp *layers.TCP) { tcp.DataOffset = 4 },
		func(ip *layers.IPv4, tcp *layers.TCP) { tcp.DataOffset = 15 },
		func(ip *layers.IPv4, tcp *layers.TCP) { tcp.FIN = true },
		func(ip *layers.IPv4, tcp *layers.TCP) { tcp.RST = true },
	} {
		header, segment := *ip, *syn
		mutate(&header, &segment)
		if packet := tcpFrame(t, &header, &segment); link.allows(packet) {
			t.Errorf("admitted invalid SYN %x", packet)
		}
	}
}

func TestLiveHostAddresses(t *testing.T) {
	local := &net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}
	const host = "203.0.113.7"
	link := newFilter(t, Policy{Default: "deny", Rules: []Rule{{"allow", host}}})
	var err error
	var addresses []net.Addr
	link.interfaceAddrs = func() ([]net.Addr, error) { return addresses, err }
	for _, packet := range [][]byte{datagram(t, host, 443, nil), syn(t, host, 443)} {
		addresses, err = []net.Addr{local}, nil
		for _, tc := range []struct {
			last byte
			bits int
			want bool
		}{
			{5, 24, true}, {7, 24, false}, {6, 30, false}, {6, 31, true}, {6, 32, true},
		} {
			local.IP, local.Mask = net.IPv4(203, 0, 113, tc.last), net.CIDRMask(tc.bits, 32)
			if link.allows(packet) != tc.want {
				t.Errorf("host interface %v: want %s allowed=%v", local, host, tc.want)
			}
		}
		err = errors.New("interface lookup failed")
		if link.allows(packet) {
			t.Error("accepted packet after interface lookup failed")
		}
		addresses, err = nil, nil
		if link.allows(packet) {
			t.Error("accepted packet with no host addresses")
		}
	}
}

func TestUnicastOnly(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	for _, host := range []string{"0.0.0.0", "0.1.2.3", "127.1.2.3", "169.254.1.1", "224.0.0.1", "255.255.255.255", "203.0.113.0", "203.0.113.255"} {
		if link.allows(datagram(t, host, 123, nil)) {
			t.Errorf("allowed non-external destination %s", host)
		}
	}
	if !link.allows(datagram(t, "10.0.0.8", 123, nil)) {
		t.Fatal("denied remote private network peer")
	}
}

func TestFrameMTU(t *testing.T) {
	link := newFilter(t, Policy{Default: "allow"})
	// Linux and the virtual NIC use a 1500-byte MTU, excluding Ethernet.
	for _, size := range []int{1500, 1501} {
		if link.allows(datagram(t, "198.51.100.23", 443, make([]byte, size-20-8))) != (size == 1500) {
			t.Errorf("unexpected admission of %d-byte IPv4 packet", size)
		}
	}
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
