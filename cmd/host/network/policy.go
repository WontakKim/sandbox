package network

import (
	"errors"
	"fmt"
	"net/netip"
	"slices"
)

const (
	GuestIP    = "192.168.127.2"
	GatewayIP  = "192.168.127.1"
	PrefixBits = 24
)

var (
	gatewayIP = netip.MustParseAddr(GatewayIP)
	subnet    = netip.PrefixFrom(gatewayIP, PrefixBits).Masked()
)

// Policy is the resolved, approved workspace policy. Both port lists must
// already be deduplicated. The two directions are independent.
type Policy struct {
	Default string
	Rules   []Rule
	Forward []uint16
	Reverse []uint16
}

type Rule struct {
	Action  string
	Address string
}

type policy struct {
	allowByDefault bool
	rules          map[netip.Addr]bool
	forward        []uint16
	reverse        map[uint16]bool
}

func (p Policy) compile() (*policy, error) {
	if p.Default != "allow" && p.Default != "deny" {
		return nil, errors.New("network default must be allow or deny")
	}
	result := &policy{allowByDefault: p.Default == "allow", rules: make(map[netip.Addr]bool)}
	for i, rule := range p.Rules {
		if rule.Action != "allow" && rule.Action != "deny" {
			return nil, fmt.Errorf("network rule %d: expected allow or deny", i+1)
		}
		ip, err := netip.ParseAddr(rule.Address)
		if err != nil || !isRoutable(ip) {
			return nil, fmt.Errorf("network rule %d: expected a reachable IPv4 address", i+1)
		}
		if _, exists := result.rules[ip]; exists {
			return nil, fmt.Errorf("network rule %d: duplicate destination", i+1)
		}
		result.rules[ip] = rule.Action == "allow"
	}
	if _, err := portSet(p.Forward); err != nil {
		return nil, fmt.Errorf("forward: %w", err)
	}
	reverse, err := portSet(p.Reverse)
	if err != nil {
		return nil, fmt.Errorf("reverse: %w", err)
	}
	result.forward, result.reverse = slices.Clone(p.Forward), reverse
	return result, nil
}

func portSet(ports []uint16) (map[uint16]bool, error) {
	seen := make(map[uint16]bool, len(ports))
	for _, port := range ports {
		if port < 1024 || seen[port] {
			return nil, errors.New("expected unique TCP ports from 1024 to 65535")
		}
		seen[port] = true
	}
	return seen, nil
}

func isRoutable(ip netip.Addr) bool {
	return ip.Is4() && ip.As4()[0] != 0 && ip.IsGlobalUnicast() && (!subnet.Contains(ip) || ip == gatewayIP)
}

func (p *policy) allows(ip netip.Addr) bool {
	if allowed, exists := p.rules[ip]; exists {
		return allowed
	}
	return p.allowByDefault
}
