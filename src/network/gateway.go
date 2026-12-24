package main

import (
	"context"
	"errors"
	"io"
	"net"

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
	if _, err := io.WriteString(ready, "READY\n"); err != nil {
		return err
	}
	err = gateway.AcceptStdio(context.Background(), &guestLink{Conn: conn, interfaceAddrs: net.InterfaceAddrs, policy: policy})
	if errors.Is(err, io.EOF) {
		return nil
	}
	return err
}
