package main

import (
	"bytes"
	"io"
	"net"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestNetworkArguments(t *testing.T) {
	args := []string{"/path/to/container", "vm"}
	const deny = `{"default":"deny","rules":[]}`
	input := strings.NewReader(deny)
	if policy, err := readStartupPolicy(args, input); err != nil || policy != nil || input.Len() != len(deny) {
		t.Fatalf("two-argument startup should ignore stdin: %v, %v", policy, err)
	}
	configured := append(args, "--policy")
	policy, err := readStartupPolicy(configured, input)
	if err != nil || policy == nil || input.Len() != 0 {
		t.Fatalf("expected policy from stdin, got %v, %v", policy, err)
	}
	guest := guestLink{policy: policy}
	if guest.allows(syn(t, "192.168.127.1", 53)) {
		t.Error("startup policy failed to block gateway DNS")
	}
	for _, invalid := range [][]string{
		nil, {"container", "vm"}, {"/container", "-vm", "--policy"},
		append(args, "--unknown"), append(configured, "--policy"),
	} {
		if _, err := readStartupPolicy(invalid, strings.NewReader(deny)); err == nil {
			t.Errorf("accepted bad arguments %q", invalid)
		}
	}
	for _, invalid := range []string{"", "{}", `{"default":"allow","rules":[{"deny":"*.example.com"}]}`} {
		if _, err := readStartupPolicy(configured, strings.NewReader(invalid)); err == nil {
			t.Errorf("accepted invalid policy %q", invalid)
		}
	}
}

func TestGuestCommand(t *testing.T) {
	for _, tc := range []struct {
		policy      *egressPolicy
		wantReverse bool
	}{
		{nil, false},
		{mustReadPolicy(t, `{"default":"deny","rules":[]}`), false},
		{mustReadPolicy(t, `{"default":"allow","rules":[],"reverse":[]}`), false},
		{mustReadPolicy(t, `{"default":"deny","rules":[],"reverse":[2345]}`), true},
	} {
		cmd, hasReverse := guestCommand([]string{"/container", "vm"}, 123, tc.policy)
		if hasReverse != tc.wantReverse || slices.Contains(cmd.Args, "--reverse") != tc.wantReverse {
			t.Errorf("guest setup request and expected acknowledgment must match reverse ports: %v", tc.policy)
		}
	}
}

func TestBootstrap(t *testing.T) {
	for _, tc := range []struct {
		reverse, hostsReady, validReply, wantReady bool
	}{
		{false, false, true, true},
		{false, false, false, false},
		{true, false, true, false}, // An older helper only echoes the challenge.
		{true, true, true, true},
		{true, true, false, false},
	} {
		host, guest := net.Pipe()
		deadline := time.Now().Add(2 * time.Second)
		host.SetDeadline(deadline)
		guest.SetDeadline(deadline)
		binary := []byte{0, 1, 2, 0xff}
		done := make(chan error, 1)
		go func() { done <- startGuest(host, binary, tc.reverse) }()
		got := make([]byte, len(binary))
		if _, err := io.ReadFull(guest, got); err != nil || !bytes.Equal(binary, got) {
			t.Fatalf("corrupt guest upload: %v", err)
		}
		// A buffered copy utility can consume bytes beyond the requested binary.
		// The challenge must wait until the bootstrap confirms the copy is done.
		if _, err := guest.Write([]byte("+")); err != nil {
			t.Fatal(err)
		}
		var reply [16]byte
		if _, err := io.ReadFull(guest, reply[:]); err != nil {
			t.Fatal(err)
		}
		if !tc.validReply {
			reply[0] ^= 1
		}
		if tc.hostsReady {
			if _, err := io.WriteString(guest, "host.sbx ready!\n"); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := guest.Write(reply[:]); err != nil {
			t.Fatal(err)
		}
		if err := <-done; (err == nil) != tc.wantReady {
			t.Errorf("guest acknowledgement %+v: %v", tc, err)
		}
		host.Close()
		guest.Close()
	}
}
