package main

import (
	"bytes"
	"encoding/hex"
	"errors"
	"net"
	"strings"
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

func mustReadPolicy(t *testing.T, input string) *egressPolicy {
	t.Helper()
	policy, err := readPolicy(strings.NewReader(input))
	if err != nil {
		t.Fatal(err)
	}
	return policy
}

func TestPolicyFrames(t *testing.T) {
	guest := guestLink{interfaceAddrs: func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}}
	for _, tc := range []struct {
		input string
		host  string
		want  bool
	}{
		{`{"default":"deny","rules":[]}`, "198.51.100.23", false},
		{`{"default":"deny","rules":[]}`, "192.168.127.1", false},
		{`{"default":"allow","rules":[]}`, "198.51.100.23", true},
		{`{"default":"allow","rules":[]}`, "192.168.127.1", true},
		{`{"default":"deny","rules":[{"deny":"198.51.100.24"},{"allow":"198.51.100.23"}]}`, "198.51.100.23", true},
		{`{"default":"deny","rules":[{"allow":"198.51.100.23"}]}`, "198.51.100.24", false},
		{`{"rules":[{"deny":"198.51.100.23"}],"default":"allow"}`, "198.51.100.23", false},
		{`{"default":"deny","rules":[{"allow":"192.168.127.1"}]}`, "192.168.127.1", true},
		{`{"default":"allow","rules":[{"deny":"192.168.127.1"}]}`, "192.168.127.1", false},
	} {
		guest.policy = mustReadPolicy(t, tc.input)
		port := 443
		if tc.host == "192.168.127.1" {
			port = 53
		}
		ack := tcpFrame(t, guestIPv4(tc.host, layers.IPProtocolTCP), &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), DataOffset: 5, ACK: true})
		for name, frame := range map[string][]byte{
			"SYN": syn(t, tc.host, port),
			"ACK": ack,
			"UDP": datagram(t, tc.host, port, []byte("data")),
			"DNS": datagram(t, tc.host, 53, []byte("query")),
		} {
			if guest.allows(frame) != tc.want {
				t.Errorf("%s: want %s to %s allowed=%v", tc.input, name, tc.host, tc.want)
			}
		}
	}
}

func TestReverseFrames(t *testing.T) {
	const gateway = "192.168.127.1"
	guest := guestLink{interfaceAddrs: func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}}
	for _, tc := range []struct {
		input        string
		allowsDNS    bool
		allowsRemote bool
	}{
		{`{"default":"deny","rules":[],"reverse":[1024,65535]}`, false, false},
		{`{"default":"allow","rules":[{"deny":"192.168.127.1"}],"reverse":[1024,65535]}`, false, true},
		{`{"default":"deny","rules":[{"allow":"192.168.127.1"}],"reverse":[1024,65535]}`, true, false},
		{`{"default":"allow","rules":[],"reverse":[1024,65535]}`, true, true},
	} {
		guest.policy = mustReadPolicy(t, tc.input)
		for _, port := range []int{53, 1024, 1025, 65535} {
			ack := tcpFrame(t, guestIPv4(gateway, layers.IPProtocolTCP), &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), DataOffset: 5, ACK: true})
			wantDNS := port == 53 && tc.allowsDNS
			wantTCP := wantDNS || port == 1024 || port == 65535
			if guest.allows(syn(t, gateway, port)) != wantTCP || guest.allows(ack) != wantTCP || guest.allows(datagram(t, gateway, port, nil)) != wantDNS {
				t.Errorf("%s: expected port %d TCP=%v, UDP=%v", tc.input, port, wantTCP, wantDNS)
			}
		}
		for _, address := range []string{"127.0.0.1", "192.168.127.2", "203.0.113.5"} {
			if guest.allows(syn(t, address, 1024)) {
				t.Errorf("%s: reverse port bypassed exclusion for %s", tc.input, address)
			}
		}
		if guest.allows(syn(t, "198.51.100.23", 1024)) != tc.allowsRemote {
			t.Errorf("%s: reverse port changed external access", tc.input)
		}
	}
}

func TestPolicyCannotOverrideGatewayChecks(t *testing.T) {
	guest := guestLink{
		policy: mustReadPolicy(t, `{"default":"deny","rules":[{"allow":"203.0.113.5"},{"allow":"192.168.127.1"}]}`),
		interfaceAddrs: func() ([]net.Addr, error) {
			return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
		},
	}
	for _, host := range []string{"203.0.113.5", "192.168.127.1"} {
		if guest.allows(syn(t, host, 443)) || guest.allows(datagram(t, host, 443, nil)) {
			t.Errorf("allow rule bypassed intrinsic protection for %s", host)
		}
	}
	guest.interfaceAddrs = func() ([]net.Addr, error) { return nil, errors.New("lookup failed") }
	if guest.allows(syn(t, "203.0.113.5", 443)) {
		t.Error("allowed dialing without host address check")
	}
}

func TestOnlyDNSOnPrivateLink(t *testing.T) {
	link := guestLink{interfaceAddrs: func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}}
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
	link := guestLink{interfaceAddrs: net.InterfaceAddrs}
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
	link := guestLink{interfaceAddrs: net.InterfaceAddrs}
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
	link := guestLink{interfaceAddrs: net.InterfaceAddrs}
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
	var err error
	link := guestLink{interfaceAddrs: func() ([]net.Addr, error) { return []net.Addr{local}, err }}
	packet := datagram(t, "203.0.113.7", 443, nil)
	if !link.allows(packet) {
		t.Fatal("a remote peer on the host's subnet must be reachable")
	}
	local.IP = net.IPv4(203, 0, 113, 7)
	if link.allows(packet) {
		t.Fatal("an address assigned to the host after startup must be blocked")
	}
	local.IP = net.IPv4(203, 0, 113, 5)
	err = errors.New("interface lookup failed")
	if link.allows(packet) {
		t.Fatal("an unavailable host address list must fail closed")
	}
}

func TestUnicastOnly(t *testing.T) {
	link := guestLink{interfaceAddrs: func() ([]net.Addr, error) {
		return []net.Addr{&net.IPNet{IP: net.IPv4(203, 0, 113, 5), Mask: net.CIDRMask(24, 32)}}, nil
	}}
	for _, host := range []string{"0.0.0.0", "0.1.2.3", "127.1.2.3", "169.254.1.1", "224.0.0.1", "255.255.255.255", "203.0.113.255"} {
		if link.allows(datagram(t, host, 123, nil)) {
			t.Errorf("allowed non-external destination %s", host)
		}
	}
	if !link.allows(datagram(t, "10.0.0.8", 123, nil)) {
		t.Fatal("denied remote private network peer")
	}
}
