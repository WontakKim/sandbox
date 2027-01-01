package share

import (
	"context"
	"errors"
	"sync"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/guest/bootstrap"
	"sbx/proto/guest"
)

type Files struct {
	mu     sync.Mutex // One outstanding request per stream, including READY.
	stream guest.Guest_ShareFilesServer
	offer  *guest.FileOffer
	ctx    context.Context
	cancel context.CancelFunc
}

func Receive(stream guest.Guest_ShareFilesServer) (*Files, error) {
	frame, err := stream.Recv()
	if err != nil {
		return nil, err
	}
	offer := frame.GetOffer()
	if !bootstrap.ValidID(offer.GetContainerId()) || len(offer.Files) == 0 {
		return nil, errors.New("invalid container file offer")
	}
	seen := map[string]bool{}
	for _, m := range offer.Files {
		if m.GetKind() != guest.Mount_FILE || !bootstrap.ValidID(m.FileId) || seen[m.FileId] || m.Tag != "" || m.RelativePath != "" {
			return nil, errors.New("invalid file capability")
		}
		seen[m.FileId] = true
	}
	ctx, cancel := context.WithCancel(stream.Context())
	return &Files{stream: stream, offer: offer, ctx: ctx, cancel: cancel}, nil
}

func (f *Files) ContainerID() string { return f.offer.ContainerId }

func (f *Files) Active() bool { return f == nil || f.ctx.Err() == nil }

// A nil stream is valid only for Containers without file mounts.
func (f *Files) Matches(mounts []*guest.Mount) bool {
	var files []*guest.Mount
	if f != nil {
		files = f.offer.Files
	}
	for _, m := range mounts {
		if m.GetKind() != guest.Mount_FILE {
			continue
		}
		if len(files) == 0 || !proto.Equal(files[0], m) {
			return false
		}
		files = files[1:]
	}
	return len(files) == 0 && f.Active()
}

func (f *Files) Serve() error {
	f.mu.Lock()
	err := f.stream.Send(&guest.FileRequest{Kind: guest.FileRequest_READY})
	f.mu.Unlock()
	if err != nil {
		return err
	}
	<-f.ctx.Done()
	return nil
}

func (f *Files) Close() {
	if f != nil {
		f.cancel()
	}
}
