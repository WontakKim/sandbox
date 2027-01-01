package guest

import (
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func (s *server) Execute(stream Guest_ExecuteServer) error {
	if s.identity.Mode != Mode_RUNTIME {
		return status.Error(codes.PermissionDenied, "execution requires a runtime Guest")
	}
	return s.GuestServer.Execute(&execution{Guest_ExecuteServer: stream, server: s})
}

type execution struct {
	Guest_ExecuteServer
	server     *server
	hasProcess bool
}

func (s *execution) Recv() (*ExecuteRequest, error) {
	frame, err := s.Guest_ExecuteServer.Recv()
	if err != nil {
		return nil, err
	}
	if s.hasProcess {
		if !frame.GetInput().IsValid() {
			return nil, status.Error(codes.InvalidArgument, "expected terminal input")
		}
		return frame, nil
	}
	p := frame.GetProcess()
	if err := s.server.checkOperation(p.GetOperation()); err != nil {
		return nil, err
	}
	if p.ContainerId == "" || p.ProcessId == "" || len(p.Args) == 0 || p.Args[0] == "" || (p.Terminal != nil && !p.Terminal.IsValid()) {
		return nil, status.Error(codes.InvalidArgument, "invalid Process request")
	}
	s.hasProcess = true
	return frame, nil
}
