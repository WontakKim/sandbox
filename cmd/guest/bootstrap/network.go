package bootstrap

import (
	"errors"
	"net/netip"

	"sbx/proto/guest"
)

type Link struct {
	Address         netip.Prefix
	Gateway         netip.Addr
	Hosts, Resolver string
}

func Network(mode guest.Mode, n *guest.Network) (Link, error) {
	var link Link
	if mode == guest.Mode_PREPARATION || n == nil || mode != guest.Mode_RUNTIME && len(n.Forward) != 0 {
		return link, errors.New("invalid network for guest role")
	}
	address, err := netip.ParsePrefix(n.AddressCidr)
	if err != nil || !address.Addr().Is4() || !address.Addr().IsGlobalUnicast() {
		return link, errors.New("expected an IPv4 interface prefix")
	}
	gateway, err := netip.ParseAddr(n.Gateway)
	if err != nil || !gateway.IsGlobalUnicast() || !address.Contains(gateway) || gateway == address.Addr() || n.Dns != gateway.String() {
		return link, errors.New("expected gateway DNS on the guest link")
	}
	for _, port := range n.Forward {
		if port < 1024 || port > 65535 {
			return link, errors.New("invalid forward port")
		}
	}
	link.Address = address
	link.Gateway = gateway
	link.Hosts = "127.0.0.1 localhost\n" + n.Gateway + " host.sbx\n"
	link.Resolver = "nameserver " + n.Dns + "\n"
	return link, nil
}
