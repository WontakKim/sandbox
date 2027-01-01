package host

import (
	"context"
	"errors"
	"os"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
)

// IsValidReply checks correlation and choice, not consent. Cancellation is valid.
func (p *Prompt) IsValidReply(d *Decision) bool {
	if p.GetId() == "" || p.Id != d.GetPromptId() {
		return false
	}
	switch p.Kind {
	case Prompt_PROJECT_TRUST:
		return d.Choice == Decision_TRUST || d.Choice == Decision_RESTRICT || d.Choice == Decision_CANCEL
	case Prompt_HOST_ACCESS, Prompt_CONFIRM:
		return d.Choice == Decision_APPROVE || d.Choice == Decision_CANCEL
	default:
		return false
	}
}

type server struct {
	HostServer
	identity *Identity
}

func NewServer(workspaceID, runID string, handler HostServer) (*grpc.Server, error) {
	if runID == "" || handler == nil {
		return nil, errors.New("Host requires a run ID and handler")
	}
	s := rpc.NewServer()
	RegisterHostServer(s, &server{handler, &Identity{
		Version: rpc.Version, WorkspaceId: workspaceID, RunId: runID, Pid: int64(os.Getpid()),
	}})
	return s, nil
}

func (s *server) Handshake(_ context.Context, hello *rpc.Hello) (*Identity, error) {
	if hello.GetVersion() != rpc.Version {
		return nil, status.Error(codes.FailedPrecondition, "unsupported Host protocol version")
	}
	return s.identity, nil
}
