package main

import (
	"bytes"
	"io"
	"net"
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

func TestBootstrap(t *testing.T) {
	for _, valid := range []bool{true, false} {
		host, guest := net.Pipe()
		deadline := time.Now().Add(2 * time.Second)
		host.SetDeadline(deadline)
		guest.SetDeadline(deadline)
		binary := []byte{0, 1, 2, 0xff}
		done := make(chan error, 1)
		go func() { done <- startGuest(host, binary) }()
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
		if !valid {
			reply[0] ^= 1
		}
		if _, err := guest.Write(reply[:]); err != nil {
			t.Fatal(err)
		}
		if err := <-done; (err == nil) != valid {
			t.Errorf("guest acknowledgement valid=%v: %v", valid, err)
		}
		host.Close()
		guest.Close()
	}
}
