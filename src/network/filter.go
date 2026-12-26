package main

import (
	"encoding/binary"
	"net"

	"network/link"

	"gvisor.dev/gvisor/pkg/tcpip/checksum"
	"gvisor.dev/gvisor/pkg/tcpip/header"
)

// AcceptStdio has no dial hook. Admit only a complete frame at a time,
// immediately before the switch consumes it.
type guestLink struct {
	net.Conn
	interfaceAddrs func() ([]net.Addr, error)
	policy         *egressPolicy
	frame          link.Frame
	pending        []byte
}

func (guest *guestLink) Read(p []byte) (int, error) {
	for len(guest.pending) == 0 {
		frame, err := guest.frame.ReadFromStream(guest.Conn)
		if err != nil {
			return 0, err
		}
		if guest.allows(frame[2:]) {
			guest.pending = frame
		}
	}
	n := copy(p, guest.pending)
	guest.pending = guest.pending[n:]
	return n, nil
}

func (guest *guestLink) allows(frame header.Ethernet) bool {
	if len(frame) < header.EthernetMinimumSize || frame.SourceAddress() != link.GuestMAC {
		return false
	}
	payload := frame[header.EthernetMinimumSize:]
	if frame.Type() == header.ARPProtocolNumber {
		return allowsARP(frame, header.ARP(payload))
	}
	if frame.Type() != header.IPv4ProtocolNumber || frame.DestinationAddress() != link.GatewayMAC {
		return false
	}
	// The virtual NIC advertises RX checksum offload to gVisor. Verify here,
	// rejecting options and fragments so the checked address is the one dialed.
	ip := header.IPv4(payload)
	if !ip.IsValid(len(ip)) || ip.HeaderLength() != header.IPv4MinimumSize || int(ip.TotalLength()) != len(ip) ||
		ip.Flags()&^header.IPv4FlagDontFragment != 0 || ip.FragmentOffset() != 0 || ip.TTL() == 0 ||
		!ip.IsChecksumValid() || !link.GuestIP.Equal(ip.SourceAddressSlice()) {
		return false
	}
	destination := net.IP(ip.DestinationAddressSlice())
	port := destinationPort(ip)
	if port == 0 || !isRoutableIPv4(destination) {
		return false
	}
	if link.GatewayIP.Equal(destination) {
		if port == 53 {
			return guest.policy == nil || guest.policy.allows([4]byte(destination))
		}
		return ip.TransportProtocol() == header.TCPProtocolNumber && guest.policy != nil && guest.policy.reverse[port]
	}
	if guest.policy != nil && !guest.policy.allows([4]byte(destination)) {
		return false
	}
	// The pinned TCP forwarder only dials on SYN. Other segments cannot
	// retarget an established socket. Every UDP datagram can start a flow.
	if ip.TransportProtocol() == header.TCPProtocolNumber && header.TCP(ip.Payload()).Flags()&header.TCPFlagSyn == 0 {
		return true
	}
	addresses, err := guest.interfaceAddrs()
	if err != nil || len(addresses) == 0 {
		return false
	}
	for _, address := range addresses {
		local, ok := address.(*net.IPNet)
		if !ok || local.IP.Equal(destination) {
			return false
		}
		if ones, bits := local.Mask.Size(); bits == 32 && ones < 31 && local.Contains(destination) {
			hostMask := ^binary.BigEndian.Uint32(local.Mask)
			host := binary.BigEndian.Uint32(destination) & hostMask
			if host == 0 || host == hostMask {
				return false
			}
		}
	}
	return true
}

func isRoutableIPv4(ip net.IP) bool {
	return ip[0] != 0 && ip.IsGlobalUnicast() && (!link.Subnet.Contains(ip) || link.GatewayIP.Equal(ip))
}

func allowsARP(frame header.Ethernet, arp header.ARP) bool {
	if len(arp) != header.ARPSize || !arp.IsValid() || string(arp.HardwareAddressSender()) != link.GuestMAC ||
		!link.GuestIP.Equal(arp.ProtocolAddressSender()) || !link.GatewayIP.Equal(arp.ProtocolAddressTarget()) {
		return false
	}
	if arp.Op() == header.ARPRequest {
		return frame.DestinationAddress() == link.GatewayMAC || frame.DestinationAddress() == header.EthernetBroadcastAddress
	}
	return arp.Op() == header.ARPReply && frame.DestinationAddress() == link.GatewayMAC && string(arp.HardwareAddressTarget()) == link.GatewayMAC
}

// Zero denotes an invalid or unsupported transport.
func destinationPort(ip header.IPv4) uint16 {
	payload := ip.Payload()
	var port uint16
	switch ip.TransportProtocol() {
	case header.TCPProtocolNumber:
		tcp := header.TCP(payload)
		if len(tcp) < header.TCPMinimumSize || tcp.DataOffset() < header.TCPMinimumSize || int(tcp.DataOffset()) > len(tcp) {
			return 0
		}
		if tcp.Flags()&header.TCPFlagSyn != 0 && tcp.Flags()&(header.TCPFlagFin|header.TCPFlagRst) != 0 {
			return 0
		}
		port = tcp.DestinationPort()
	case header.UDPProtocolNumber:
		udp := header.UDP(payload)
		// gvisor-tap-vsock binds DHCP on every virtual address.
		if len(udp) < header.UDPMinimumSize || int(udp.Length()) != len(udp) || udp.DestinationPort() == 67 {
			return 0
		}
		port = udp.DestinationPort()
		if udp.Checksum() == 0 { // IPv4 UDP permits an omitted checksum.
			return port
		}
	default:
		return 0
	}
	pseudo := header.PseudoHeaderChecksum(ip.TransportProtocol(), ip.SourceAddress(), ip.DestinationAddress(), uint16(len(payload)))
	if checksum.Checksum(payload, pseudo) != 0xffff {
		return 0
	}
	return port
}
