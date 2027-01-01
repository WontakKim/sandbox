package network

import (
	"context"
	"net"
	"strconv"
	"sync"
	"time"

	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/stack"
	"gvisor.dev/gvisor/pkg/tcpip/transport/tcp"
	"gvisor.dev/gvisor/pkg/tcpip/transport/udp"
	"gvisor.dev/gvisor/pkg/waiter"
)

// gVisor presents the original IPv4 destination as the local endpoint.
// Never let a missing virtual service turn into an outbound dial.
func (g *Gateway) startEgress(dial dialFunc) {
	dialRemote := func(network string, id stack.TransportEndpointID) (net.Conn, error) {
		address := net.JoinHostPort(id.LocalAddress.String(), strconv.Itoa(int(id.LocalPort)))
		return dial(g.ctx, network, address)
	}
	streams := tcp.NewForwarder(g.stack, 0, 128, func(r *tcp.ForwarderRequest) {
		// gVisor dispatches SYN requests asynchronously, even across shutdown.
		g.mu.Lock()
		if g.ctx.Err() != nil || r.ID().LocalAddress.As4() == gatewayIP.As4() {
			g.mu.Unlock()
			r.Complete(false)
			return
		}
		g.workers.Add(1)
		g.mu.Unlock()
		defer g.workers.Done()
		host, err := dialRemote("tcp4", r.ID())
		if err != nil {
			r.Complete(g.ctx.Err() == nil)
			return
		}
		if g.ctx.Err() != nil {
			r.Complete(false)
			host.Close()
			return
		}
		var queue waiter.Queue
		endpoint, failure := r.CreateEndpoint(&queue)
		r.Complete(false)
		if failure != nil {
			host.Close()
			return
		}
		relay(g.ctx, gonet.NewTCPConn(&queue, endpoint), host.(*net.TCPConn), 0)
	})
	packets := udp.NewForwarder(g.stack, func(r *udp.ForwarderRequest) bool {
		if r.ID().LocalAddress.As4() == gatewayIP.As4() {
			return false
		}
		var queue waiter.Queue
		endpoint, failure := r.CreateEndpoint(&queue)
		if failure != nil {
			return false
		}
		guest := gonet.NewUDPConn(&queue, endpoint)
		g.workers.Go(func() {
			defer guest.Close()
			host, err := dialRemote("udp4", r.ID())
			if err != nil {
				return
			}
			defer host.Close()
			relayDatagrams(g.ctx, guest, host)
		})
		return true
	})
	g.stack.SetTransportProtocolHandler(tcp.ProtocolNumber, streams.HandlePacket)
	g.stack.SetTransportProtocolHandler(udp.ProtocolNumber, packets.HandlePacket)
}

func relayDatagrams(ctx context.Context, guest, host net.Conn) {
	closeBoth := func() { guest.Close(); host.Close() }
	stop := context.AfterFunc(ctx, closeBoth)
	defer stop()
	copyDatagrams := func(dst, src net.Conn) {
		defer closeBoth()
		var data [65507]byte // Maximum UDP payload in an IPv4 packet.
		for {
			deadline := time.Now().Add(90 * time.Second)
			if src.SetReadDeadline(deadline) != nil {
				return
			}
			n, err := src.Read(data[:])
			if err != nil {
				return
			}
			if _, err := dst.Write(data[:n]); err != nil {
				return
			}
		}
	}
	var reply sync.WaitGroup
	reply.Go(func() { copyDatagrams(guest, host) })
	copyDatagrams(host, guest)
	reply.Wait()
}
