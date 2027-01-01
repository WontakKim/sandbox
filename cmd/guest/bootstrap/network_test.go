package bootstrap

import (
	"strings"
	"testing"

	"sbx/proto/guest"
)

func TestWorkspaceNetwork(t *testing.T) {
	n := &guest.Network{AddressCidr: "192.168.127.2/24", Gateway: "192.168.127.1", Dns: "192.168.127.1", Forward: []uint32{3000, 65535}}
	got, err := Network(guest.Mode_RUNTIME, n)
	if err != nil || got.Address.String() != n.AddressCidr || got.Gateway.String() != n.Gateway ||
		!strings.Contains(got.Hosts, n.Gateway+" host.sbx\n") || got.Resolver != "nameserver "+n.Dns+"\n" {
		t.Fatal(got, err)
	}
	if _, err := Network(guest.Mode_RUNTIME, nil); err == nil {
		t.Fatal("no runtime network")
	}
	for _, mode := range []guest.Mode{guest.Mode_PREPARATION, guest.Mode_BUILDER} {
		if _, err := Network(mode, n); err == nil {
			t.Fatal("workspace forwarding outside runtime")
		}
	}
	n.Forward = nil
	if _, err := Network(guest.Mode_BUILDER, n); err != nil {
		t.Fatal(err)
	}
	n.Dns += "\nnameserver 1.1.1.1"
	if _, err := Network(guest.Mode_RUNTIME, n); err == nil {
		t.Fatal("resolver injection")
	}
	n.Dns = n.Gateway
	n.Gateway = "10.0.0.1"
	if _, err := Network(guest.Mode_RUNTIME, n); err == nil {
		t.Fatal("off-link gateway")
	}
}
