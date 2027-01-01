package guest

import (
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
)

// MaxFileIO bounds a single FUSE request below the transport frame limit.
const MaxFileIO = 128 << 10

func (s *server) ShareFiles(stream Guest_ShareFilesServer) error {
	if s.identity.Mode != Mode_RUNTIME {
		return status.Error(codes.PermissionDenied, "file sharing requires a runtime Guest")
	}
	return s.GuestServer.ShareFiles(&fileStream{stream, s.identity})
}

type fileStream struct {
	Guest_ShareFilesServer
	expected *Identity
}

func (s *fileStream) Recv() (*FileReply, error) {
	r, err := s.Guest_ShareFilesServer.Recv()
	if err != nil {
		return nil, err
	}
	if s.expected != nil {
		if !proto.Equal(s.expected, r.GetOffer().GetIdentity()) {
			return nil, status.Error(codes.FailedPrecondition, "file offer belongs to another Guest boot")
		}
		s.expected = nil
	} else if r.Offer != nil {
		return nil, status.Error(codes.InvalidArgument, "unexpected file offer")
	}
	return r, nil
}
