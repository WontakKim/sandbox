package guest

import (
	"bytes"
	"context"
	"errors"
	"io"
	"math"

	"sbx/cmd/host/network"
	"sbx/proto"
	wire "sbx/proto/guest"
)

func (c *Client) Inventory(ctx context.Context) (*wire.InventoryReply, error) {
	if c.identity.Mode != wire.Mode_RUNTIME {
		return nil, errors.New("inventory requires a runtime Guest")
	}
	reply, err := c.peer.Inventory(ctx, &rpc.Empty{})
	if err != nil {
		return nil, errors.Join(ctx.Err(), errors.New("cannot retrieve Guest inventory"))
	}
	containers := make(map[string]bool)
	for _, id := range reply.ContainerIds {
		if !guestID.MatchString(id) || containers[id] {
			return nil, errors.New("invalid Guest container inventory")
		}
		containers[id] = true
	}
	processes := make(map[string]bool)
	for _, p := range reply.Processes {
		if !containers[p.GetContainerId()] || !guestID.MatchString(p.ProcessId) || processes[p.ProcessId] {
			return nil, errors.New("invalid Guest process inventory")
		}
		processes[p.ProcessId] = true
	}
	listening := make(map[uint32]bool)
	for _, port := range reply.ListeningForward {
		if port < 1024 || port > math.MaxUint16 || listening[port] {
			return nil, errors.New("invalid Guest listener inventory")
		}
		listening[port] = true
	}
	return reply, nil
}

func (c *Client) ListeningPorts(ctx context.Context, approved []uint16) ([]uint16, error) {
	reply, err := c.Inventory(ctx)
	if err != nil {
		return nil, err
	}
	allowed := make(map[uint16]bool)
	for _, port := range approved {
		allowed[port] = true
	}
	var ports []uint16
	for _, port := range reply.ListeningForward {
		if !allowed[uint16(port)] {
			return nil, errors.New("Guest reported an unapproved forward port")
		}
		ports = append(ports, uint16(port))
	}
	return ports, nil
}

// DialLocalhost is for the gateway's approved forward ports. The Guest has
// no dial confirmation frame; a TCP refusal surfaces during relay.
func (c *Client) DialLocalhost(parent context.Context, port uint16) (network.Stream, error) {
	if c.identity.Mode != wire.Mode_RUNTIME || port < 1024 {
		return nil, errors.New("invalid Guest forward request")
	}
	ctx, cancel := context.WithCancel(parent)
	stream, err := c.peer.Forward(ctx)
	if err == nil {
		err = stream.Send(&wire.ForwardRequest{Frame: &wire.ForwardRequest_Port{Port: uint32(port)}})
	}
	if err != nil {
		cancel()
		return nil, errors.Join(parent.Err(), errors.New("cannot open Guest forward stream"))
	}
	return &forward{stream: stream, cancel: cancel}, nil
}

type forward struct {
	stream  wire.Guest_ForwardClient
	cancel  context.CancelFunc
	pending []byte
}

func (f *forward) Read(b []byte) (int, error) {
	for len(b) > 0 && len(f.pending) == 0 {
		reply, err := f.stream.Recv()
		if err == io.EOF {
			return 0, io.EOF
		}
		if err != nil {
			return 0, errors.New("cannot read Guest forward stream")
		}
		f.pending = reply.Data
	}
	n := copy(b, f.pending)
	f.pending = f.pending[n:]
	return n, nil
}

func (f *forward) Write(b []byte) (int, error) {
	written := 0
	for len(b) > 0 {
		n := min(len(b), 32<<10)
		frame := &wire.ForwardRequest{Frame: &wire.ForwardRequest_Data{Data: bytes.Clone(b[:n])}}
		if err := f.stream.Send(frame); err != nil {
			return written, errors.New("cannot write Guest forward stream")
		}
		written += n
		b = b[n:]
	}
	return written, nil
}

func (f *forward) CloseWrite() error { return f.stream.CloseSend() }
func (f *forward) Close() error      { f.cancel(); return nil }
