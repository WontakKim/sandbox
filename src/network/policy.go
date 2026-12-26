package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/netip"
)

type egressPolicy struct {
	allowByDefault bool
	rules          map[[4]byte]bool
	reverse        map[uint16]bool
}

func (policy *egressPolicy) allows(destination [4]byte) bool {
	if allowed, ok := policy.rules[destination]; ok {
		return allowed
	}
	return policy.allowByDefault
}

func consumeDelimiter(decoder *json.Decoder, delimiter json.Delim) bool {
	token, err := decoder.Token()
	return err == nil && token == delimiter
}

func readPolicy(input io.Reader) (*egressPolicy, error) {
	const maxSize = 64 << 10
	data, err := io.ReadAll(io.LimitReader(input, maxSize+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxSize {
		return nil, errors.New("policy exceeds 64 KiB")
	}
	// Decoding into structs or maps would accept duplicate keys.
	decoder := json.NewDecoder(bytes.NewReader(data))
	if !consumeDelimiter(decoder, '{') {
		return nil, errors.New("expected a JSON policy object")
	}
	policy := &egressPolicy{}
	var defaultAction string
	for decoder.More() {
		key, err := decoder.Token()
		if err != nil {
			return nil, err
		}
		switch key {
		case "default":
			if defaultAction != "" || decoder.Decode(&defaultAction) != nil ||
				(defaultAction != "allow" && defaultAction != "deny") {
				return nil, errors.New("expected one default of allow or deny")
			}
			policy.allowByDefault = defaultAction == "allow"
		case "rules":
			if policy.rules != nil || !consumeDelimiter(decoder, '[') {
				return nil, errors.New("expected one rules array")
			}
			if err := policy.readRules(decoder); err != nil {
				return nil, err
			}
		case "reverse":
			var ports []uint16
			if policy.reverse != nil || decoder.Decode(&ports) != nil || ports == nil {
				return nil, errors.New("expected one reverse array of integer TCP ports")
			}
			policy.reverse = make(map[uint16]bool)
			for _, port := range ports {
				if port < 1024 || policy.reverse[port] {
					return nil, errors.New("expected unique reverse TCP ports from 1024 to 65535")
				}
				policy.reverse[port] = true
			}
		default:
			return nil, errors.New("unknown policy field; expected default, rules and optional reverse")
		}
	}
	if !consumeDelimiter(decoder, '}') || defaultAction == "" || policy.rules == nil {
		return nil, errors.New("expected policy with default and rules")
	}
	if _, err := decoder.Token(); err != io.EOF {
		return nil, errors.New("unexpected data after policy")
	}
	return policy, nil
}

func (policy *egressPolicy) readRules(decoder *json.Decoder) error {
	policy.rules = make(map[[4]byte]bool)
	for i := 1; decoder.More(); i++ {
		if !consumeDelimiter(decoder, '{') {
			return fmt.Errorf("rule %d: expected an object", i)
		}
		action, err := decoder.Token()
		var target string
		if err != nil || (action != "allow" && action != "deny") ||
			decoder.Decode(&target) != nil || !consumeDelimiter(decoder, '}') {
			return fmt.Errorf("rule %d: expected only allow or deny; HTTP methods and paths are unsupported", i)
		}
		address, err := netip.ParseAddr(target)
		if err != nil || !address.Is4() {
			return fmt.Errorf("rule %d: expected an exact IPv4 address; hostnames and wildcards are unsupported", i)
		}
		ip := address.As4()
		if !isRoutableIPv4(ip[:]) {
			return fmt.Errorf("rule %d: destination unreachable through the gateway", i)
		}
		if _, seen := policy.rules[ip]; seen {
			return fmt.Errorf("rule %d: destination already matched by an earlier rule", i)
		}
		policy.rules[ip] = action == "allow"
	}
	if !consumeDelimiter(decoder, ']') {
		return errors.New("invalid rules array")
	}
	return nil
}
