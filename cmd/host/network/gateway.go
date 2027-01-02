package network

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"sync"
	"syscall"
	"time"

	"github.com/containers/gvisor-tap-vsock/pkg/services/dns"
	"github.com/containers/gvisor-tap-vsock/pkg/tap"
	"golang.org/x/sys/unix"
	"gvisor.dev/gvisor/pkg/buffer"
	"gvisor.dev/gvisor/pkg/tcpip"
	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/header"
	"gvisor.dev/gvisor/pkg/tcpip/network/arp"
	"gvisor.dev/gvisor/pkg/tcpip/network/ipv4"
	"gvisor.dev/gvisor/pkg/tcpip/stack"
	"gvisor.dev/gvisor/pkg/tcpip/transport/tcp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/udp"
)

type Gateway struct {
	ctx        context.Context
	cancel     context.CancelCauseFunc
	file       *os.File
	host       net.Conn
	stack      *stack.Stack
	workers    sync.WaitGroup
	mu         sync.Mutex
	forward    []uint16
	forwardErr error
	closeOnce  sync.Once
}

// OpenBuilder permits build egress subject to the built-in exclusions. It
// never consumes workspace rules, forwarding grants or reverse ports.
func OpenBuilder() (*Gateway, error) {
	return Open(Policy{Default: "allow"})
}

func Open(input Policy) (*Gateway, error) {
	return open(input, net.InterfaceAddrs, (&net.Dialer{Timeout: 30 * time.Second}).DialContext)
}

type dialFunc func(context.Context, string, string) (net.Conn, error)

func open(input Policy, interfaces func() ([]net.Addr, error), dial dialFunc) (*Gateway, error) {
	p, err := input.compile()
	if err != nil {
		return nil, err
	}
	endpoint, err := tap.NewLinkEndpoint(false, MTU, gatewayMAC, GatewayIP, nil)
	if err != nil {
		return nil, fmt.Errorf("create network endpoint: %w", err)
	}
	host, file, err := socketPair()
	if err != nil {
		return nil, fmt.Errorf("create network socket pair: %w", err)
	}
	ctx, cancel := context.WithCancelCause(context.Background())
	g := &Gateway{ctx: ctx, cancel: cancel, host: host, file: file, forward: p.forward}
	endpoint.Connect(&datagramLink{host, cancel})
	// Own the stack: virtualnetwork.Close only closes its port forwarder.
	g.stack = stack.New(stack.Options{
		NetworkProtocols:   []stack.NetworkProtocolFactory{ipv4.NewProtocol, arp.NewProtocol},
		TransportProtocols: []stack.TransportProtocolFactory{tcp.NewProtocol, udp.NewProtocol},
	})
	if err := g.configure(endpoint); err != nil {
		g.Close()
		return nil, fmt.Errorf("configure network: %w", err)
	}
	g.startEgress(dial)
	for port := range p.reverse {
		if err := g.startReverse(port); err != nil {
			g.Close()
			return nil, err
		}
	}
	g.workers.Go(func() { g.receive(endpoint, filter{p, interfaces}) })
	return g, nil
}

func (g *Gateway) configure(endpoint *tap.LinkEndpoint) error {
	if err := g.stack.CreateNIC(1, endpoint); err != nil {
		return errors.New(err.String())
	}
	addr := tcpip.AddressWithPrefix{Address: tcpip.AddrFrom4(gatewayIP.As4()), PrefixLen: PrefixBits}
	if err := g.stack.AddProtocolAddress(1, tcpip.ProtocolAddress{
		Protocol: ipv4.ProtocolNumber, AddressWithPrefix: addr,
	}, stack.AddressProperties{}); err != nil {
		return errors.New(err.String())
	}
	// Terminate admitted flows locally and return replies as their original peers.
	if err := g.stack.SetPromiscuousMode(1, true); err != nil {
		return errors.New(err.String())
	}
	if err := g.stack.SetSpoofing(1, true); err != nil {
		return errors.New(err.String())
	}
	g.stack.SetRouteTable([]tcpip.Route{{Destination: addr.Subnet(), NIC: 1}})
	return g.startDNS()
}

func gatewayAddress(port uint16) tcpip.FullAddress {
	return tcpip.FullAddress{NIC: 1, Addr: tcpip.AddrFrom4(gatewayIP.As4()), Port: port}
}

func (g *Gateway) startDNS() error {
	address := gatewayAddress(53)
	packets, err := gonet.DialUDP(g.stack, &address, nil, ipv4.ProtocolNumber)
	if err != nil {
		return err
	}
	listener, err := gonet.ListenTCP(g.stack, address, ipv4.ProtocolNumber)
	if err != nil {
		return err
	}
	server, err := dns.New(packets, listener, nil)
	if err != nil {
		return err
	}
	for _, serve := range []func() error{server.Serve, server.ServeTCP} {
		g.workers.Go(func() {
			if err := serve(); err != nil {
				g.cancel(fmt.Errorf("serve virtual DNS: %w", err))
			}
		})
	}
	return nil
}

func socketPair() (net.Conn, *os.File, error) {
	// Darwin has no SOCK_CLOEXEC. Do not leak a network endpoint to a child.
	syscall.ForkLock.RLock()
	pair, err := unix.Socketpair(unix.AF_UNIX, unix.SOCK_DGRAM, 0)
	if err == nil {
		unix.CloseOnExec(pair[0])
		unix.CloseOnExec(pair[1])
	}
	syscall.ForkLock.RUnlock()
	if err != nil {
		return nil, nil, err
	}
	host := os.NewFile(uintptr(pair[0]), "gateway")
	guest := os.NewFile(uintptr(pair[1]), "virtio-net")
	conn, err := net.FileConn(host)
	host.Close()
	if err != nil {
		guest.Close()
		return nil, nil, err
	}
	return conn, guest, nil
}

// Attachment is borrowed by the VM until it stops. Close the Gateway afterward.
func (g *Gateway) Attachment() *os.File { return g.file }

func (g *Gateway) Done() <-chan struct{} { return g.ctx.Done() }

func (g *Gateway) Err() error {
	if err := context.Cause(g.ctx); err != context.Canceled {
		return err
	}
	return nil
}

func (g *Gateway) Close() error {
	g.closeOnce.Do(func() {
		g.mu.Lock()
		g.cancel(nil)
		g.mu.Unlock()
		g.host.Close()
		g.file.Close()
		g.stack.Close()
		g.workers.Wait()
		g.stack.Wait()
	})
	return g.Err()
}

func (g *Gateway) receive(endpoint *tap.LinkEndpoint, filter filter) {
	// One extra byte distinguishes a truncated oversized datagram from a full frame.
	var frame [header.EthernetMinimumSize + MTU + 1]byte
	for g.ctx.Err() == nil {
		n, err := g.host.Read(frame[:])
		if err != nil {
			g.cancel(fmt.Errorf("read network datagram: %w", err))
			return
		}
		if !filter.allows(frame[:n]) {
			continue
		}
		packet := stack.NewPacketBuffer(stack.PacketBufferOptions{
			Payload: buffer.MakeWithData(frame[header.EthernetMinimumSize:n]),
		})
		endpoint.DeliverNetworkPacket(header.Ethernet(frame[:n]).Type(), packet)
		packet.DecRef()
	}
}

type datagramLink struct {
	conn   net.Conn
	cancel context.CancelCauseFunc
}

func (link *datagramLink) DeliverNetworkPacket(_ tcpip.NetworkProtocolNumber, packet *stack.PacketBuffer) {
	view := packet.ToView()
	defer view.Release()
	if _, err := link.conn.Write(view.AsSlice()); err != nil && !errors.Is(err, unix.ENOBUFS) {
		link.cancel(fmt.Errorf("write network datagram: %w", err))
	}
}
