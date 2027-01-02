package network

import (
	"context"
	"fmt"
	"io"
	"net"
	"strconv"
	"sync"
	"time"

	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/network/ipv4"
)

// Stream supports concurrent reads and writes. Close must unblock both,
// whereas CloseWrite signals EOF without discarding the peer's reply.
type Stream interface {
	io.ReadWriteCloser
	CloseWrite() error
}

func loopback(port uint16) string {
	return net.JoinHostPort("127.0.0.1", strconv.Itoa(int(port)))
}

func (g *Gateway) startReverse(port uint16) error {
	listener, err := gonet.ListenTCP(g.stack, gatewayAddress(port), ipv4.ProtocolNumber)
	if err != nil {
		return fmt.Errorf("listen on reverse TCP port %d: %w", port, err)
	}
	g.workers.Go(func() {
		for {
			guest, err := listener.Accept()
			if err != nil {
				g.cancel(fmt.Errorf("accept reverse TCP port %d: %w", port, err))
				return
			}
			g.workers.Go(func() {
				host, err := (&net.Dialer{}).DialContext(g.ctx, "tcp4", loopback(port))
				if err != nil {
					guest.Close()
					return
				}
				relay(g.ctx, guest.(*gonet.TCPConn), host.(*net.TCPConn), 0)
			})
		}
	})
	return nil
}

// relay takes ownership of both streams; io.Closer need not be idempotent.
func relay(ctx context.Context, client, server Stream, replyLimit time.Duration) {
	closeBoth := sync.OnceFunc(func() {
		client.Close()
		server.Close()
	})
	defer closeBoth()
	interrupt := func() {
		// Interrupted forward clients must not keep the Mac port in TIME_WAIT.
		if local, ok := client.(*net.TCPConn); ok {
			local.SetLinger(0)
		}
		closeBoth()
	}
	stop := context.AfterFunc(ctx, interrupt)
	defer stop()
	copyStream := func(dst, src Stream) {
		if _, err := io.Copy(dst, src); err != nil || dst.CloseWrite() != nil {
			interrupt()
		}
	}
	var reply sync.WaitGroup
	reply.Go(func() { copyStream(client, server) })
	copyStream(server, client)
	if replyLimit > 0 {
		timer := time.AfterFunc(replyLimit, interrupt)
		defer timer.Stop()
	}
	reply.Wait()
}
