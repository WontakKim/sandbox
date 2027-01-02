// Package share serves only a Container's pre-opened regular files.
package share

import (
	"context"
	"crypto/rand"
	"errors"
	"time"

	"google.golang.org/protobuf/proto"

	"sbx/cmd/host/config"
	"sbx/proto"
	"sbx/proto/guest"
)

type Files struct {
	Mounts []*guest.Mount
	Done   <-chan struct{} // Closed on loss or revocation; nil without files.
	cancel context.CancelFunc
	err    error
}

func (files descriptors) close() error {
	var err error
	for _, f := range files {
		err = errors.Join(err, f.Close())
	}
	return err
}

// Open uses the verified Guest client and a Container-lifetime context. Append
// Mounts to CreateContainer, then Close on failure or after StopContainer.
func Open(ctx context.Context, client guest.GuestClient, id *guest.Identity, containerID string, access *config.Access) (_ *Files, err error) {
	if id.GetMode() != guest.Mode_RUNTIME || id.Version != rpc.Version || id.RunId == "" || id.BootId == "" || containerID == "" || access == nil {
		return nil, errors.New("file sharing requires a verified runtime Guest and approved access")
	}
	if err := access.Recheck(); err != nil {
		return nil, err
	}
	files := descriptors{}
	defer func() {
		if err != nil {
			err = errors.Join(err, files.close())
		}
	}()
	var mounts []*guest.Mount
	for _, g := range access.Mounts {
		if g.Source.Directory {
			continue
		}
		f, err := pin(g)
		if err != nil {
			return nil, err
		}
		key := rand.Text()
		files[key] = f
		mounts = append(mounts, &guest.Mount{Kind: guest.Mount_FILE, FileId: key, Target: g.Target, Writable: g.Writable})
	}
	if len(files) == 0 {
		return &Files{}, nil
	}
	if err := access.Recheck(); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithCancel(ctx)
	deadline := time.AfterFunc(10*time.Second, cancel)
	defer func() {
		if err != nil {
			deadline.Stop()
			cancel()
		}
	}()
	stream, err := client.ShareFiles(ctx)
	if err != nil {
		return nil, err
	}
	offer := &guest.FileOffer{Identity: id, ContainerId: containerID, Files: mounts}
	if err := stream.Send(&guest.FileReply{Offer: offer}); err != nil {
		return nil, err
	}
	ready, err := stream.Recv()
	if err != nil || !proto.Equal(ready, &guest.FileRequest{Kind: guest.FileRequest_READY}) || !deadline.Stop() || ctx.Err() != nil {
		return nil, errors.New("runtime Guest did not accept approved files")
	}
	done := make(chan struct{})
	s := &Files{Mounts: mounts, Done: done, cancel: cancel}
	go func() {
		defer close(done)
		defer cancel()
		for {
			request, err := stream.Recv()
			if err != nil || ctx.Err() != nil || stream.Send(files.handle(request)) != nil {
				break
			}
		}
		s.err = files.close()
	}()
	return s, nil
}

func (s *Files) Close() error {
	if s.cancel != nil {
		s.cancel()
		<-s.Done
	}
	return s.err
}
