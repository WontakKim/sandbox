package network

import (
	"encoding/binary"
	"net"
	"net/netip"

	"gvisor.dev/gvisor/pkg/tcpip"
	"gvisor.dev/gvisor/pkg/tcpip/checksum"
	"gvisor.dev/gvisor/pkg/tcpip/header"
)

const (
	MTU        = 1500
	GuestMAC   = "02:00:00:00:00:02"
	gatewayMAC = "02:00:00:00:00:01"
)

var (
	guestIP     = netip.MustParseAddr(GuestIP)
	guestLink   = mustMAC(GuestMAC)
	gatewayLink = mustMAC(gatewayMAC)
)

func mustMAC(address string) tcpip.LinkAddress {
	link, err := tcpip.ParseMACAddress(address)
	if err != nil {
		panic(err)
	}
	return link
}

type filter struct {
	policy         *policy
	interfaceAddrs func() ([]net.Addr, error)
}

func (f filter) allows(frame header.Ethernet) bool {
	if len(frame) < header.EthernetMinimumSize || len(frame) > header.EthernetMinimumSize+MTU || frame.SourceAddress() != guestLink {
		return false
	}
	payload := frame[header.EthernetMinimumSize:]
	if frame.Type() == header.ARPProtocolNumber {
		return allowsARP(frame, header.ARP(payload))
	}
	if frame.Type() != header.IPv4ProtocolNumber || frame.DestinationAddress() != gatewayLink {
		return false
	}
	// The tap endpoint advertises RX checksum offload. Check here, before
	// gVisor can reassemble fragments or interpret address-changing options.
	ip := header.IPv4(payload)
	if !ip.IsValid(len(ip)) || ip.HeaderLength() != header.IPv4MinimumSize || int(ip.TotalLength()) != len(ip) ||
		ip.Flags()&^header.IPv4FlagDontFragment != 0 || ip.FragmentOffset() != 0 || ip.TTL() == 0 ||
		!ip.IsChecksumValid() || ip.SourceAddress().As4() != guestIP.As4() {
		return false
	}
	destination := netip.AddrFrom4(ip.DestinationAddress().As4())
	port := destinationPort(ip)
	if port == 0 || !isRoutable(destination) {
		return false
	}
	if destination == gatewayIP {
		if port == 53 {
			return f.policy.allows(destination)
		}
		return ip.TransportProtocol() == header.TCPProtocolNumber && f.policy.reverse[port]
	}
	if !f.policy.allows(destination) {
		return false
	}
	// Only SYN can start a new TCP flow. Every UDP datagram can start one.
	if ip.TransportProtocol() == header.TCPProtocolNumber && header.TCP(ip.Payload()).Flags()&header.TCPFlagSyn == 0 {
		return true
	}
	return f.isRemote(ip.DestinationAddressSlice())
}

func (f filter) isRemote(destination net.IP) bool {
	addresses, err := f.interfaceAddrs()
	if err != nil || len(addresses) == 0 {
		return false
	}
	for _, address := range addresses {
		local, ok := address.(*net.IPNet)
		if !ok || local == nil || local.IP.Equal(destination) {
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

func allowsARP(frame header.Ethernet, arp header.ARP) bool {
	if len(arp) != header.ARPSize || !arp.IsValid() || tcpip.LinkAddress(arp.HardwareAddressSender()) != guestLink ||
		[4]byte(arp.ProtocolAddressSender()) != guestIP.As4() || [4]byte(arp.ProtocolAddressTarget()) != gatewayIP.As4() {
		return false
	}
	if arp.Op() == header.ARPRequest {
		return frame.DestinationAddress() == gatewayLink || frame.DestinationAddress() == header.EthernetBroadcastAddress
	}
	return arp.Op() == header.ARPReply && frame.DestinationAddress() == gatewayLink && tcpip.LinkAddress(arp.HardwareAddressTarget()) == gatewayLink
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
		// DHCP is reserved on the static link.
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
