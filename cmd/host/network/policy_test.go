package network

import (
	"net/netip"
	"testing"
)

func TestPolicy(t *testing.T) {
	for _, action := range []string{"allow", "deny"} {
		input := Policy{
			Default: action,
			Rules:   []Rule{{"allow", "10.0.0.8"}, {"deny", "198.51.100.23"}},
			Forward: []uint16{1024, 65535}, Reverse: []uint16{1024, 65535},
		}
		policy, err := input.compile()
		if err != nil {
			t.Fatal(err)
		}
		input.Rules[0].Action = "deny"
		for address, want := range map[string]bool{"10.0.0.8": true, "198.51.100.23": false, "198.51.100.24": action == "allow"} {
			if policy.allows(netip.MustParseAddr(address)) != want {
				t.Errorf("default %s: want %s allowed=%v", action, address, want)
			}
		}
	}
}

func TestInvalidPolicy(t *testing.T) {
	for _, action := range []string{"", "ALLOW", "block"} {
		if _, err := (Policy{Default: action}).compile(); err == nil {
			t.Errorf("accepted default %q", action)
		}
		if _, err := (Policy{Default: "deny", Rules: []Rule{{action, "198.51.100.23"}}}).compile(); err == nil {
			t.Errorf("accepted action %q", action)
		}
	}
	for _, address := range []string{
		"api.example.com", "*.example.com", "*", "", "https://api.example.com/",
		"198.51.100.23:443", "198.51.100.0/24", "198.51.100.023", " 198.51.100.23",
		"198.51.100.256", "::ffff:198.51.100.23", "2001:db8::1", "0.1.2.3", "127.0.0.1",
		"169.254.1.2", "224.0.0.1", "255.255.255.255", "192.168.127.2",
	} {
		if _, err := (Policy{Default: "deny", Rules: []Rule{{"allow", address}}}).compile(); err == nil {
			t.Errorf("accepted unsupported or unreachable address %q", address)
		}
	}
	for _, first := range []string{"allow", "deny"} {
		for _, second := range []string{"allow", "deny"} {
			rules := []Rule{{first, "198.51.100.23"}, {second, "198.51.100.23"}}
			if _, err := (Policy{Default: "allow", Rules: rules}).compile(); err == nil {
				t.Errorf("accepted duplicate destination: %v", rules)
			}
		}
	}
	for _, ports := range [][]uint16{{0}, {53}, {1023}, {2345, 1024, 2345}} {
		for _, p := range []Policy{{Default: "allow", Forward: ports}, {Default: "deny", Reverse: ports}} {
			if _, err := p.compile(); err == nil {
				t.Errorf("accepted invalid resolved ports %+v", p)
			}
		}
	}
}
