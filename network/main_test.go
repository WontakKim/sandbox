package main

import (
	"bytes"
	"io"
	"net"
	"testing"
	"time"
)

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
