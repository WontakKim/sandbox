// Package builder resolves approved definitions to verified, pinned OCI images.
package builder

import (
	"context"
	"errors"
	"strings"
	"time"

	"github.com/opencontainers/go-digest"

	"sbx/cmd/host/image"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
)

type Request struct {
	Definition *image.Definition
	Explicit   bool
	DownloadCA []byte
	// Recheck verifies that the original definition and grants still apply
	// without prompting. Fence excludes trust revocation during publication.
	Recheck func(context.Context) error
	Fence   func(context.Context) (release func(), err error)
}

type runner func(context.Context, *queue, stage, *image.Inputs, func(context.Context) error) (digest.Digest, error)

type job struct {
	Request
	store *image.Store
	queue *queue
	run   runner
}

func (b Builder) resolve(ctx context.Context, r Request, run runner) (*image.Pin, error) {
	if r.Definition == nil || r.Recheck == nil || strings.HasPrefix(r.Definition.Reference(), "workspace/") && r.Fence == nil {
		return nil, errors.New("a captured image and its approval checks are required")
	}
	if err := r.Recheck(ctx); err != nil {
		return nil, err
	}
	root, err := storage.Init(b.Home)
	if err != nil {
		return nil, err
	}
	store, err := image.Open(root)
	if err != nil {
		return nil, err
	}
	j := job{Request: r, store: store, run: run}
	if !r.Explicit {
		if strings.HasPrefix(r.Definition.Reference(), "global/") {
			return store.Pin(ctx, r.Definition.Reference())
		}
		pin, err := j.selectImage(ctx, r.Definition, false)
		if pin != nil || err != nil {
			return pin, err
		}
	}
	j.queue, err = acquire(ctx, b.Home)
	if err != nil {
		return nil, err
	}
	defer j.queue.lock.Close()
	if err := j.queue.recover(ctx); err != nil {
		return nil, err
	}
	if err := r.Recheck(ctx); err != nil {
		return nil, err
	}
	return j.selectImage(ctx, r.Definition, r.Explicit)
}

// With no lease, only inspect. Re-select the entire dependency chain once
// queued: another Host may have published the requested image or its parent.
func (j *job) selectImage(ctx context.Context, d *image.Definition, explicit bool) (*image.Pin, error) {
	if name, ok := strings.CutPrefix(d.Parent(), "builtin/"); ok {
		parent, err := image.Builtin(name)
		if err != nil {
			return nil, err
		}
		pin, err := j.selectImage(ctx, parent, false)
		if err != nil || pin == nil {
			return nil, err
		}
		defer pin.Close()
	}
	build, err := j.store.Select(ctx, d)
	if err != nil {
		return nil, err
	}
	defer build.Close()
	if !explicit && build.Current != nil {
		pin := build.Current
		build.Current = nil
		return pin, nil
	}
	if j.queue == nil {
		return nil, nil
	}
	if err := j.build(ctx, build); err != nil {
		return nil, err
	}
	return j.store.Pin(ctx, d.Reference())
}

func (j *job) build(ctx context.Context, build *image.Build) (err error) {
	q := j.queue
	s, err := q.createStage()
	if err != nil {
		return err
	}
	defer func() {
		if errors.Is(err, errRecovery) {
			return
		}
		cleanup, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		err = errors.Join(err, q.discard(cleanup, s))
	}()
	in, err := build.Stage(s.data(), j.DownloadCA)
	if err != nil {
		return err
	}
	id, err := j.run(ctx, q, s, in, j.Recheck)
	if err != nil {
		return err
	}
	if err := vm.CheckDetached(s.Disk); err != nil {
		return errors.Join(errRecovery, err)
	}
	if j.Fence != nil {
		release, err := j.Fence(ctx)
		if err != nil {
			return err
		}
		if release == nil {
			return errors.New("missing publication fence release")
		}
		defer release()
	}
	if err := j.Recheck(ctx); err != nil {
		return err
	}
	if err := q.verify(s); err != nil {
		return err
	}
	return in.Publish(ctx, id)
}
