package builder

import (
	"context"
	"errors"
	"os"
	"sync"
	"time"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/moby/buildkit/client"
	"github.com/moby/buildkit/session"
	"github.com/moby/buildkit/session/secrets/secretsprovider"
	"github.com/opencontainers/go-digest"
	"github.com/tonistiigi/fsutil"

	"sbx/cmd/host/image"
)

type options struct {
	client.SolveOpt
	root   *os.Root
	output *outputStore
}

// BuildKit stops the session on return, but gRPC Stop does not join
// outstanding handlers. Seal admission and wait for existing writers.
func (o *options) Close() error {
	o.output.mu.Lock()
	o.output.closed = true
	o.output.drained = make(chan struct{})
	if o.output.writers == 0 {
		close(o.output.drained)
	}
	o.output.mu.Unlock()
	select {
	case <-o.output.drained:
		return o.root.Close()
	case <-time.After(10 * time.Second):
		return errors.Join(errRecovery, errors.New("export writers failed to drain"), o.root.Close())
	}
}

func solveOptions(in *image.Inputs) (*options, error) {
	root, err := os.OpenRoot(in.ContextDir)
	if err != nil {
		return nil, err
	}
	contextFS := fsutil.NewRootFS(fsutil.NewRoot(root))
	output := &outputStore{readOnlyStore: readOnlyStore{in.Output}}
	opt := client.SolveOpt{
		Frontend:      "dockerfile.v0",
		FrontendAttrs: map[string]string{"filename": "Containerfile", "platform": image.Platform},
		LocalMounts:   map[string]fsutil.FS{"dockerfile": contextFS, "context": contextFS},
		Exports: []client.ExportEntry{{
			Type:        client.ExporterOCI,
			Attrs:       map[string]string{"tar": "false", "oci-mediatypes": "true"},
			OutputStore: output,
		}},
	}
	if in.Parent != nil {
		opt.OCIStores = map[string]content.Store{"parent": readOnlyStore{in.Parent}}
		opt.FrontendAttrs["context:sbx/"+in.ParentName] = "oci-layout:parent@" + in.ParentDigest.String()
	}
	if len(in.DownloadCA) != 0 {
		opt.Session = []session.Attachable{secretsprovider.FromMap(map[string][]byte{"sbx-download-ca": in.DownloadCA})}
	}
	return &options{SolveOpt: opt, root: root, output: output}, nil
}

type outputStore struct {
	readOnlyStore
	mu      sync.Mutex
	closed  bool
	writers int
	drained chan struct{}
}

func (s *outputStore) Writer(ctx context.Context, opts ...content.WriterOpt) (content.Writer, error) {
	s.mu.Lock()
	if s.closed {
		s.mu.Unlock()
		return nil, os.ErrClosed
	}
	s.writers++
	s.mu.Unlock()
	w, err := s.Store.Writer(ctx, opts...)
	if err != nil {
		s.done()
		return nil, err
	}
	return &exportWriter{Writer: w, done: sync.OnceFunc(s.done)}, nil
}

func (s *outputStore) done() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.writers--
	if s.closed && s.writers == 0 {
		close(s.drained)
	}
}

type exportWriter struct {
	content.Writer
	done func()
}

func (w *exportWriter) Close() error {
	defer w.done()
	return w.Writer.Close()
}

func (w *exportWriter) Commit(ctx context.Context, size int64, id digest.Digest, opts ...content.Opt) error {
	defer w.done()
	return w.Writer.Commit(ctx, size, id, opts...)
}

type readOnlyStore struct{ content.Store }

func (readOnlyStore) Update(context.Context, content.Info, ...string) (content.Info, error) {
	return content.Info{}, os.ErrPermission
}
func (readOnlyStore) Delete(context.Context, digest.Digest) error { return os.ErrPermission }
func (readOnlyStore) Abort(context.Context, string) error         { return os.ErrPermission }
func (readOnlyStore) Writer(context.Context, ...content.WriterOpt) (content.Writer, error) {
	return nil, os.ErrPermission
}
