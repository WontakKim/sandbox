package guest_test

import (
	"bytes"
	"context"
	"errors"
	"io"
	"slices"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/network"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func (p *peer) Forward(stream wire.Guest_ForwardServer) error {
	p.calls.Add(1)
	port, err := wire.ReadForwardPort(stream, &wire.Network{Forward: []uint32{5173}})
	if err != nil || port != 5173 {
		p.t.Errorf("wrong opening frame: %d, %v", port, err)
		return err
	}
	return p.forward(stream)
}

func TestForwardHalfClose(t *testing.T) {
	payload := bytes.Repeat([]byte{0, 255, 4}, rpc.MaxMessageBytes/2)
	p := &peer{forward: func(stream wire.Guest_ForwardServer) error {
		var received []byte
		for {
			frame, err := stream.Recv()
			if err == io.EOF {
				break
			}
			if err != nil {
				return err
			}
			received = append(received, frame.GetData()...)
		}
		if !bytes.Equal(received, payload) {
			t.Error("incomplete request")
		}
		for _, part := range []string{"reply", " after EOF"} {
			if err := stream.Send(&wire.ForwardReply{Data: []byte(part)}); err != nil {
				return err
			}
		}
		return nil
	}}
	ctx, c := connect(t, wire.Mode_RUNTIME, p)
	var gatewayPeer network.Guest = c
	stream, err := gatewayPeer.DialLocalhost(ctx, 5173)
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Close()
	if n, err := stream.Write(payload); err != nil || n != len(payload) {
		t.Fatalf("write %d: %v", n, err)
	}
	if err := stream.CloseWrite(); err != nil {
		t.Fatal(err)
	}
	first := make([]byte, 1)
	if _, err := io.ReadFull(stream, first); err != nil {
		t.Fatal(err)
	}
	rest, err := io.ReadAll(stream)
	if err != nil || string(first)+string(rest) != "reply after EOF" {
		t.Fatalf("lost reply %q %q: %v", first, rest, err)
	}
}

func TestCloseForward(t *testing.T) {
	for _, byContext := range []bool{false, true} {
		opened, closed := make(chan struct{}), make(chan struct{})
		p := &peer{forward: func(stream wire.Guest_ForwardServer) error {
			if _, err := stream.Recv(); err != nil {
				return err
			}
			close(opened)
			<-stream.Context().Done()
			close(closed)
			return nil
		}}
		ctx, c := connect(t, wire.Mode_RUNTIME, p)
		child, cancel := context.WithCancel(ctx)
		stream, err := c.DialLocalhost(child, 5173)
		if err != nil {
			cancel()
			t.Fatal(err)
		}
		done := make(chan error, 2)
		go func() { _, err := stream.Read(make([]byte, 1)); done <- err }()
		go func() {
			chunk := make([]byte, 32<<10)
			for {
				if _, err := stream.Write(chunk); err != nil {
					done <- err
					return
				}
			}
		}()
		select {
		case <-opened:
		case <-ctx.Done():
			cancel()
			t.Fatal("stream not opened")
		}
		if byContext {
			cancel()
		} else if err := stream.Close(); err != nil {
			t.Error(err)
		}
		for range 2 {
			select {
			case err := <-done:
				if err == nil {
					t.Error("transfer succeeded unexpectedly")
				}
			case <-ctx.Done():
				cancel()
				t.Fatal("blocked transfer")
			}
		}
		select {
		case <-closed:
		case <-ctx.Done():
			t.Error("peer did not observe cancellation")
		}
		cancel()
	}
}

func TestForwardGuards(t *testing.T) {
	for mode, port := range map[wire.Mode]uint16{wire.Mode_RUNTIME: 22, wire.Mode_BUILDER: 5173, wire.Mode_PREPARATION: 5173} {
		p := &peer{forward: func(wire.Guest_ForwardServer) error { return errors.New("wrong role") }}
		ctx, c := connect(t, mode, p)
		if stream, err := c.DialLocalhost(ctx, port); err == nil || stream != nil || p.calls.Load() != 0 {
			t.Errorf("allowed %d in %v", port, mode)
		}
	}
}

func (p *peer) Inventory(context.Context, *rpc.Empty) (*wire.InventoryReply, error) {
	p.calls.Add(1)
	if p.inventory == nil {
		return nil, errors.New(secret)
	}
	return p.inventory, nil
}

func TestInventory(t *testing.T) {
	want := &wire.InventoryReply{
		ContainerIds:     []string{"container"},
		Processes:        []*wire.RunningProcess{{ContainerId: "container", ProcessId: "process"}},
		ListeningForward: []uint32{3000},
	}
	ctx, c := connect(t, wire.Mode_RUNTIME, &peer{inventory: want})
	if got, err := c.Inventory(ctx); err != nil || !proto.Equal(got, want) {
		t.Fatalf("inventory: %v %v", got, err)
	}
	if ports, err := c.ListeningPorts(ctx, []uint16{5173, 3000}); err != nil || !slices.Equal(ports, []uint16{3000}) {
		t.Fatalf("listeners: %v %v", ports, err)
	}
	if _, err := c.ListeningPorts(ctx, []uint16{5173}); err == nil {
		t.Fatal("unapproved listener")
	}
	for _, invalid := range []*wire.InventoryReply{
		nil,
		{ContainerIds: []string{""}},
		{ContainerIds: []string{"container", "container"}},
		{Processes: want.Processes},
		{ContainerIds: want.ContainerIds, Processes: []*wire.RunningProcess{want.Processes[0], want.Processes[0]}},
		{ContainerIds: want.ContainerIds, Processes: []*wire.RunningProcess{{ContainerId: "container", ProcessId: "../other"}}},
	} {
		ctx, c := connect(t, wire.Mode_RUNTIME, &peer{inventory: invalid})
		if _, err := c.Inventory(ctx); err == nil || strings.Contains(err.Error(), secret) {
			t.Errorf("unsafe inventory %v: %v", invalid, err)
		}
	}
	for _, ports := range [][]uint32{{65536 + 3000}, {3000, 3000}, {22}} {
		ctx, c := connect(t, wire.Mode_RUNTIME, &peer{inventory: &wire.InventoryReply{ListeningForward: ports}})
		if _, err := c.ListeningPorts(ctx, []uint16{3000, 22}); err == nil {
			t.Errorf("unsafe listener list %v", ports)
		}
	}
	p := &peer{inventory: want}
	ctx, c = connect(t, wire.Mode_BUILDER, p)
	if _, err := c.Inventory(ctx); err == nil || p.calls.Load() != 0 {
		t.Fatal("queried Builder inventory")
	}
}
