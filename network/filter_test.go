package main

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
	ip := &layers.IPv4{Version: 4, TTL: 64, Protocol: layers.IPProtocolTCP, SrcIP: net.IPv4(192, 168, 127, 2), DstIP: net.ParseIP(host)}
	return tcpFrame(t, ip, &layers.TCP{SrcPort: 12345, DstPort: layers.TCPPort(port), SYN: true})
}

func tcpFrame(t *testing.T, ip *layers.IPv4, tcp *layers.TCP) []byte {
	t.Helper()
	if err := tcp.SetNetworkLayerForChecksum(ip); err != nil {
		t.Fatal(err)
	}
	buf := gopacket.NewSerializeBuffer()
	options := gopacket.SerializeOptions{FixLengths: true, ComputeChecksums: true}
	if err := gopacket.SerializeLayers(buf, options, ip, tcp); err != nil {
		t.Fatal(err)
	}
	ethernet := []byte{2, 0, 0, 0, 0, 1, 2, 0, 0, 0, 0, 2, 8, 0}
	return append(ethernet, buf.Bytes()...)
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
	for _, index := range []int{5, 11, 29} {
		spoofed := bytes.Clone(packet)
		spoofed[index] ^= 8
		if link.allows(spoofed) {
			t.Errorf("allowed spoofed peer at offset %d", index)
		}
	}
}

func TestMalformedFrames(t *testing.T) {
	link := guestLink{interfaceAddrs: net.InterfaceAddrs}
	udp := datagram(t, "192.168.127.1", 53, []byte("abcd"))
	tcp := syn(t, "192.168.127.1", 53)
	for _, valid := range [][]byte{udp, tcp} {
		for n := range len(valid) {
			if link.allows(valid[:n]) {
				t.Errorf("allowed truncated frame with %d bytes", n)
			}
		}
		if link.allows(append(bytes.Clone(valid), 1)) {
			t.Error("allowed trailing octet")
		}
	}
	ipv6 := bytes.Clone(udp)
	ipv6[13] = 0xdd
	for name, tc := range map[string]struct {
		frame []byte
		index int
		value byte
	}{
		"IPv6": {ipv6, 12, 0x86},
		"VLAN": {udp, 12, 0x81}, "IPv4 options": {udp, 14, 0x46},
		"more fragments": {udp, 20, 0x20}, "fragment offset": {udp, 21, 1}, "bad IP checksum": {tcp, 18, 1},
		"short UDP length": {udp, 39, 8}, "bad UDP checksum": {udp, 42, 0},
		"bad TCP checksum": {tcp, 39, 1}, "short TCP header": {tcp, 46, 0x40}, "long TCP header": {tcp, 46, 0xf0},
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
	ip := &layers.IPv4{Version: 4, TTL: 64, Protocol: layers.IPProtocolTCP, SrcIP: net.IPv4(192, 168, 127, 2), DstIP: net.IPv4(192, 168, 127, 1)}
	syn := &layers.TCP{SrcPort: 12345, DstPort: 53, SYN: true}
	if !link.allows(tcpFrame(t, ip, syn)) {
		t.Fatal("denied valid SYN")
	}
	for _, mutate := range []func(*layers.IPv4, *layers.TCP){
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.FragOffset = 1 },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.Flags = layers.IPv4MoreFragments },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.SrcIP = net.IPv4(192, 168, 127, 3) },
		func(ip *layers.IPv4, tcp *layers.TCP) { ip.TTL = 0 },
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
