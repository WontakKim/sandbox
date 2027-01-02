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
	"sbx/proto/host"
)

type Request struct {
	Definition *image.Definition
	Explicit   bool
	DownloadCA []byte
	// Progress runs under the queue and publication locks and must not block.
	Progress func(*host.BuildProgress)
	// Recheck verifies that the original definition and grants still apply
	// without prompting. Fence excludes trust revocation during publication.
	Recheck func(context.Context) error
	Fence   func(context.Context) (release func(), err error)
}

type runner func(context.Context, *queue, stage, *image.Inputs, func(context.Context) error, func(uint32)) (digest.Digest, error)

type job struct {
	Request
	store *image.Store
	queue *queue
	run   runner
	start time.Time
}

func (j *job) report(phase host.BuildProgress_Phase, parent bool) {
	if j.Progress != nil {
		j.Progress(&host.BuildProgress{Phase: phase, Parent: parent, ElapsedNanos: time.Since(j.start).Nanoseconds()})
	}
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
	j := job{Request: r, store: store, run: run, start: time.Now()}
	if !r.Explicit {
		j.report(host.BuildProgress_CHECK, false)
		if strings.HasPrefix(r.Definition.Reference(), "global/") {
			pin, err := store.Pin(ctx, r.Definition.Reference())
			if err == nil {
				j.report(host.BuildProgress_REUSED, false)
			}
			return pin, err
		}
		pin, err := j.selectImage(ctx, r.Definition, false)
		if pin != nil || err != nil {
			return pin, err
		}
	}
	j.report(host.BuildProgress_QUEUE, false)
	j.queue, err = acquire(ctx, b.Home)
	if err != nil {
		return nil, err
	}
	defer j.queue.lock.Close()
	j.report(host.BuildProgress_CHECK, false)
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
	if j.queue != nil && strings.HasPrefix(d.Parent(), "global/") {
		j.report(host.BuildProgress_REUSED, true)
	}
	parent := d != j.Definition
	if !explicit && build.Current != nil {
		// The unlocked parent selection is provisional until the queue recheck.
		if !parent || j.queue != nil {
			j.report(host.BuildProgress_REUSED, parent)
		}
		pin := build.Current
		build.Current = nil
		return pin, nil
	}
	if j.queue == nil {
		return nil, nil
	}
	if err := j.build(ctx, build, parent); err != nil {
		return nil, err
	}
	pin, err := j.store.Pin(ctx, d.Reference())
	if err == nil {
		j.report(host.BuildProgress_BUILT, parent)
	}
	return pin, err
}

func (j *job) build(ctx context.Context, build *image.Build, parent bool) (err error) {
	j.report(host.BuildProgress_INPUTS, parent)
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
	j.report(host.BuildProgress_SOLVE, parent)
	var report func(uint32)
	if j.Progress != nil {
		report = func(completed uint32) {
			j.Progress(&host.BuildProgress{Phase: host.BuildProgress_SOLVE, Parent: parent,
				ElapsedNanos: time.Since(j.start).Nanoseconds(), CompletedVertices: completed})
		}
	}
	id, err := j.run(ctx, q, s, in, j.Recheck, report)
	if err != nil {
		return err
	}
	j.report(host.BuildProgress_VERIFY, parent)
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
	j.report(host.BuildProgress_PUBLISH, parent)
	return in.Publish(ctx, id)
}
