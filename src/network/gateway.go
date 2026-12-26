package main

import (
	"context"
	"errors"
	"io"
	"net"
	"strconv"
	"sync"

	"network/link"

	"github.com/containers/gvisor-tap-vsock/pkg/types"
	"github.com/containers/gvisor-tap-vsock/pkg/virtualnetwork"
)

func serveGateway(conn net.Conn, ready io.Writer, policy *egressPolicy) error {
	gateway, err := virtualnetwork.New(&types.Configuration{
		MTU:               link.MTU,
		Subnet:            link.Subnet.String(),
		GatewayIP:         link.GatewayIP.String(),
		GatewayMacAddress: net.HardwareAddr(link.GatewayMAC).String(),
	})
	if err != nil {
		return err
	}
	defer gateway.Close()
	ctx, cancel := context.WithCancel(context.Background())
	var reverse sync.WaitGroup
	defer reverse.Wait()
	defer cancel()
	if policy != nil {
		for port := range policy.reverse {
			number := strconv.Itoa(int(port))
			listener, err := gateway.Listen("tcp", net.JoinHostPort(link.GatewayIP.String(), number))
			if err != nil {
				return err
			}
			defer listener.Close()
			reverse.Go(func() { serveReverse(ctx, listener, net.JoinHostPort("127.0.0.1", number)) })
		}
	}
	if _, err := io.WriteString(ready, "READY\n"); err != nil {
		return err
	}
	err = gateway.AcceptStdio(context.Background(), &guestLink{Conn: conn, interfaceAddrs: net.InterfaceAddrs, policy: policy})
	if errors.Is(err, io.EOF) {
		return nil
	}
	return err
}

func serveReverse(ctx context.Context, listener net.Listener, target string) {
	var connections sync.WaitGroup
	defer connections.Wait()
	for {
		guest, err := listener.Accept()
		if err != nil {
			return
		}
		connections.Go(func() { relayReverse(ctx, guest, target) })
	}
}

func relayReverse(ctx context.Context, guest net.Conn, target string) {
	defer guest.Close()
	host, err := (&net.Dialer{}).DialContext(ctx, "tcp4", target)
	if err != nil {
		return
	}
	defer host.Close()
	closeBoth := func() {
		guest.Close()
		host.Close()
	}
	stop := context.AfterFunc(ctx, closeBoth)
	defer stop()
	copyStream := func(dst, src net.Conn) {
		_, err := io.Copy(dst, src)
		writer, ok := dst.(interface{ CloseWrite() error })
		if err != nil || !ok || writer.CloseWrite() != nil {
			closeBoth()
		}
	}
	var response sync.WaitGroup
	response.Go(func() { copyStream(guest, host) })
	copyStream(host, guest)
	response.Wait()
}
