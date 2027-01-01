package guest

import (
	"context"
	"errors"
	"slices"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
)

type server struct {
	GuestServer
	identity *Identity
}

func isMode(mode Mode) bool {
	return mode == Mode_RUNTIME || mode == Mode_PREPARATION || mode == Mode_BUILDER
}

// NewServer binds one boot role. Serve it only on a Host-CID-filtered vsock listener.
func NewServer(mode Mode, runID, bootID string, handler GuestServer) (*grpc.Server, error) {
	if !isMode(mode) || runID == "" || bootID == "" || handler == nil {
		return nil, errors.New("Guest requires a mode, run ID, boot ID and handler")
	}
	s := rpc.NewServer()
	RegisterGuestServer(s, &server{handler, &Identity{
		Version: rpc.Version, Mode: mode, RunId: runID, BootId: bootID,
	}})
	return s, nil
}

func (s *server) Handshake(_ context.Context, hello *rpc.Hello) (*Identity, error) {
	if hello.GetVersion() != rpc.Version {
		return nil, status.Error(codes.FailedPrecondition, "unsupported Guest protocol version")
	}
	return s.identity, nil
}

func (s *server) Inventory(ctx context.Context, request *rpc.Empty) (*InventoryReply, error) {
	if s.identity.Mode != Mode_RUNTIME {
		return nil, status.Error(codes.PermissionDenied, "inventory requires a runtime Guest")
	}
	return s.GuestServer.Inventory(ctx, request)
}

// ListeningForwardPorts filters kernel listener observations without dialing services.
func (n *Network) ListeningForwardPorts(listeners []uint32) []uint32 {
	listening := make(map[uint32]bool, len(listeners))
	for _, port := range listeners {
		listening[port] = true
	}
	var ports []uint32
	for _, port := range n.GetForward() {
		if listening[port] {
			ports = append(ports, port)
		}
	}
	return ports
}

func (s *server) Forward(stream Guest_ForwardServer) error {
	if s.identity.Mode != Mode_RUNTIME {
		return status.Error(codes.PermissionDenied, "forwarding requires a runtime Guest")
	}
	return s.GuestServer.Forward(stream)
}

// ReadForwardPort consumes the opening frame. Check it against the active
// Workspace network before connecting to Guest loopback.
func ReadForwardPort(stream Guest_ForwardServer, network *Network) (uint16, error) {
	request, err := stream.Recv()
	if err != nil {
		return 0, err
	}
	port := request.GetPort()
	if port < 1024 || port > 65535 {
		return 0, status.Error(codes.InvalidArgument, "expected a TCP port from 1024 to 65535")
	}
	if !slices.Contains(network.GetForward(), port) {
		return 0, status.Error(codes.PermissionDenied, "port is not forwarded")
	}
	return uint16(port), nil
}

func (s *server) checkOperation(op *Operation) error {
	if op.GetId() == "" {
		return status.Error(codes.InvalidArgument, "missing operation ID")
	}
	if op.RunId != s.identity.RunId || op.BootId != s.identity.BootId {
		return status.Error(codes.FailedPrecondition, "operation belongs to another Guest boot")
	}
	return nil
}

func (s *server) GetOperation(ctx context.Context, op *Operation) (*Result, error) {
	if err := s.checkOperation(op); err != nil {
		return nil, err
	}
	return s.GuestServer.GetOperation(ctx, op)
}

func (s *server) Acknowledge(ctx context.Context, op *Operation) (*rpc.Empty, error) {
	if err := s.checkOperation(op); err != nil {
		return nil, err
	}
	return s.GuestServer.Acknowledge(ctx, op)
}

func (s *server) Apply(ctx context.Context, request *Mutation) (*Result, error) {
	if err := s.checkOperation(request.GetOperation()); err != nil {
		return nil, err
	}
	mode := s.identity.Mode
	var allowed bool
	switch action := request.Action.(type) {
	case *Mutation_Configure:
		allowed = mode != Mode_PREPARATION || action.Configure.Network == nil
	case *Mutation_Prepare:
		allowed = mode == Mode_PREPARATION
	case *Mutation_MountImage, *Mutation_CreateContainer, *Mutation_StopProcess, *Mutation_StopContainer:
		allowed = mode == Mode_RUNTIME
	case *Mutation_Shutdown:
		allowed = true
	default:
		return nil, status.Error(codes.InvalidArgument, "missing Guest action")
	}
	if !allowed {
		return nil, status.Error(codes.PermissionDenied, "action not permitted in this Guest mode")
	}
	return s.GuestServer.Apply(ctx, request)
}

// Verify learns the boot ID only on the first connection. Pass the recorded
// boot ID on subsequent connections to the same VM.
func Verify(ctx context.Context, client GuestClient, mode Mode, runID, bootID string) (*Identity, error) {
	got, err := client.Handshake(ctx, &rpc.Hello{Version: rpc.Version})
	if err != nil {
		return nil, err
	}
	if got.GetVersion() != rpc.Version || !isMode(mode) || got.Mode != mode || runID == "" || got.RunId != runID ||
		got.BootId == "" || (bootID != "" && got.BootId != bootID) {
		return nil, errors.New("unexpected Guest version or boot identity")
	}
	return got, nil
}
