package image

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"golang.org/x/sys/unix"
	"sbx/cmd/host/guest"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
	wire "sbx/proto/guest"
)

type cacheFixture struct {
	*Store
	journal      *state.Store
	pin          *Pin
	definition   *Definition
	dir, staging string
}

func cacheSetup(t *testing.T) *cacheFixture {
	t.Helper()
	home := temp(t)
	journal, err := state.Open(home)
	check(t, err)
	root := home + "/.sbx"
	store, err := Open(root)
	check(t, err)
	d, err := Builtin("ubuntu")
	check(t, err)
	publish(t, store, d, "base", "second")
	pin := pinned(t, store, d)
	return &cacheFixture{store, journal, pin, d, root + "/cache/prepared/builtin/ubuntu", root + "/cache/staging"}
}

func pinned(t *testing.T, s *Store, d *Definition) *Pin {
	t.Helper()
	p, err := s.Pin(t.Context(), d.Reference())
	check(t, err)
	t.Cleanup(func() { check(t, p.Close()) })
	return p
}

func namesAt(t *testing.T, dir string) []string {
	t.Helper()
	entries, err := os.ReadDir(dir)
	check(t, err)
	var names []string
	for _, e := range entries {
		names = append(names, e.Name())
	}
	return names
}

func TestPreparedMissAndHit(t *testing.T) {
	c := cacheSetup(t)
	ctx := t.Context()
	pin := c.pin
	started := 0
	run := func(ctx context.Context, cfg vm.Config, req *wire.Prepare) error {
		started++
		if cfg.Mode != wire.Mode_PREPARATION || cfg.Kind != wire.Disk_NEW || cfg.Workspace != nil || cfg.Policy != nil || req.Tag != vm.LayersTag || req.ManifestDigest != string(pin.Manifest.Digest) || len(req.Layers) != len(pin.Layers) {
			t.Fatal("incorrect preparation authority")
		}
		if len(cfg.RunID) != 32 || !strings.HasPrefix(cfg.Disk.Path, c.staging+"/prepare-"+cfg.RunID+"/") || !strings.HasPrefix(cfg.Layers, c.staging+"/prepare-"+cfg.RunID+"/") {
			t.Fatal("preparation escaped staging")
		}
		absent(t, c.dir)
		size, _, err := pin.PreparationSize(ctx)
		check(t, err)
		if cfg.Disk.Size < size || cfg.Disk.ReadOnly {
			t.Fatal("undersized or sealed working disk")
		}
		actual := namesAt(t, cfg.Layers)
		if len(actual) != len(pin.Layers) {
			t.Fatal(actual)
		}
		for i, d := range pin.Layers {
			layer := req.Layers[i]
			path := filepath.Join(cfg.Layers, d.Digest.Encoded())
			src, err := pin.LayerPath(i)
			check(t, err)
			if layer.Digest != string(d.Digest) || layer.DiffId != string(pin.Config.RootFS.DiffIDs[i]) || layer.SizeBytes != uint64(d.Size) || layer.MediaType != d.MediaType || sum(load(t, path)) != d.Digest || stat(t, path).Mode() != 0400 || os.SameFile(stat(t, src), stat(t, path)) {
				t.Fatalf("unexpected layer %d", i)
			}
		}
		l, err := c.lock(unix.LOCK_EX | unix.LOCK_NB)
		check(t, err)
		check(t, l.Close())
		cleanHeader(t, cfg.Disk)
		return nil
	}
	p, err := c.prepare(ctx, pin, c.journal, nil, run)
	check(t, err)
	check(t, p.Close())
	if !slices.Equal(namesAt(t, c.dir), []string{"manifest.json", "rootfs.ext4"}) || len(namesAt(t, c.staging)) != 0 {
		t.Fatal("incomplete publication")
	}
	root := stat(t, c.dir+"/rootfs.ext4")
	hit, err := c.prepare(ctx, pin, c.journal, nil, run)
	check(t, err)
	check(t, hit.Close())
	if p.Reused || !hit.Reused {
		t.Fatalf("cache reuse: first preparation %t, verified hit %t", p.Reused, hit.Reused)
	}
	if started != 1 || !os.SameFile(root, stat(t, c.dir+"/rootfs.ext4")) {
		t.Fatal("re-prepared a valid hit")
	}
}

func TestPreparedAbort(t *testing.T) {
	for _, failure := range []string{"unknown", "cancel", "disk", "layer", "unexpected", "conflict", "rebound", "republish", "detach"} {
		t.Run(failure, func(t *testing.T) {
			c := cacheSetup(t)
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			var keep string
			started := 0
			var disk string
			run := func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
				started++
				disk = cfg.Disk.Path
				cleanHeader(t, cfg.Disk)
				switch failure {
				case "unknown":
					return state.ErrUnknown
				case "cancel":
					cancel()
				case "disk":
					keep = disk
					check(t, os.Rename(disk, temp(t)+"/original"))
					write(t, keep, "keep")
				case "layer":
					keep = filepath.Join(cfg.Layers, namesAt(t, cfg.Layers)[0])
					check(t, os.Rename(keep, temp(t)+"/original"))
					write(t, keep, "keep")
				case "unexpected":
					keep = cfg.Layers + "/foreign"
					write(t, keep, "keep")
				case "conflict":
					keep = c.dir + "/private"
					write(t, keep, "keep")
				case "rebound":
					dir := filepath.Dir(c.dir)
					check(t, os.Rename(dir, dir+".old"))
					check(t, os.Mkdir(dir, 0700))
				case "republish":
					publish(t, c.Store, c.definition, "replacement")
				case "detach":
					f, err := os.Open(disk)
					check(t, err)
					t.Cleanup(func() { f.Close() })
					check(t, unix.Flock(int(f.Fd()), unix.LOCK_EX|unix.LOCK_NB))
				}
				return nil
			}
			if p, err := c.prepare(ctx, c.pin, c.journal, nil, run); err == nil {
				p.Close()
				t.Fatal("published uncertain result")
			}
			if started != 1 {
				t.Fatal("unexpected attempt count", started)
			}
			absent(t, c.dir+"/rootfs.ext4")
			if keep != "" && string(load(t, keep)) != "keep" {
				t.Error("replaced foreign content")
			}
			if failure == "detach" || failure == "layer" || failure == "unexpected" {
				stat(t, disk)
			}
			if (failure == "unknown" || failure == "cancel" || failure == "republish") && len(namesAt(t, c.staging)) != 0 {
				t.Error("detached failed preparation leaked")
			}
		})
	}
}

func (c *cacheFixture) ready(t *testing.T, pin *Pin) {
	t.Helper()
	p, err := c.prepare(t.Context(), pin, c.journal, nil, func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error { cleanHeader(t, cfg.Disk); return nil })
	check(t, err)
	check(t, p.Close())
}

func TestPreparedReplacement(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	old := stat(t, c.dir)
	publish(t, c.Store, c.definition, "replacement")
	pin := pinned(t, c.Store, c.definition)
	for _, fail := range []bool{true, false} {
		p, err := c.prepare(t.Context(), pin, c.journal, nil, func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
			if !os.SameFile(old, stat(t, c.dir)) {
				t.Fatal("old entry removed before publish")
			}
			if fail {
				return state.ErrUnknown
			}
			cleanHeader(t, cfg.Disk)
			return nil
		})
		if fail {
			if !errors.Is(err, state.ErrUnknown) || !os.SameFile(old, stat(t, c.dir)) {
				t.Fatal("failed replacement lost old entry or error", err)
			}
		} else {
			check(t, err)
			check(t, p.Close())
			if os.SameFile(old, stat(t, c.dir)) {
				t.Error("old root reused for new manifest")
			}
		}
		if len(namesAt(t, c.staging)) != 0 {
			t.Error("retained staging after replacement")
		}
	}
}

func TestPreparedHeldAndBusy(t *testing.T) {
	c := cacheSetup(t)
	run := func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error { cleanHeader(t, cfg.Disk); return nil }
	p, err := c.prepare(t.Context(), c.pin, c.journal, nil, run)
	check(t, err)
	defer p.Close()
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := c.prepare(ctx, c.pin, c.journal, nil, run); !errors.Is(err, context.Canceled) {
		t.Fatal(err)
	}
	same := make(chan error, 1)
	go func() {
		hit, err := c.prepare(t.Context(), c.pin, c.journal, nil, func(context.Context, vm.Config, *wire.Prepare) error { return errors.New("duplicate preparation") })
		if err == nil {
			err = hit.Close()
		}
		same <- err
	}()
	other := global(t, c.root, "other", "FROM alpine")
	publish(t, c.Store, other, "other")
	c.ready(t, pinned(t, c.Store, other))
	select {
	case err := <-same:
		t.Fatal("same reference not held", err)
	default:
	}
	check(t, p.Close())
	check(t, <-same)
}

func TestPreparedHostSpace(t *testing.T) {
	c := cacheSetup(t)
	if _, err := c.newStage(t.Context(), c.pin, storage.FileID{}, 1<<20, 1<<62); !errors.Is(err, unix.ENOSPC) {
		t.Fatal(err)
	}
	if len(namesAt(t, c.staging)) != 0 {
		t.Error("staged disk despite insufficient physical space")
	}
}

func TestPreparedPressure(t *testing.T) {
	for _, failure := range []error{guest.ErrNoSpace, errors.Join(guest.ErrNoSpace, guest.ErrAck), errors.Join(guest.ErrNoSpace, state.ErrUnknown), errors.Join(guest.ErrNoSpace, unix.EIO), unix.ENOSPC} {
		c := cacheSetup(t)
		var first vm.Config
		calls := 0
		run := func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
			calls++
			if calls == 1 {
				first = cfg
				cleanHeader(t, cfg.Disk)
				return failure
			}
			if calls != 2 || cfg.Disk.Size <= first.Disk.Size || first.Disk.ID == cfg.Disk.ID || first.RunID == cfg.RunID {
				t.Fatal("reused failed filesystem or did not grow")
			}
			absent(t, first.Disk.Path)
			cleanHeader(t, cfg.Disk)
			return nil
		}
		p, err := c.prepare(t.Context(), c.pin, c.journal, nil, run)
		if failure == guest.ErrNoSpace {
			check(t, err)
			check(t, p.Close())
			if calls != 2 {
				t.Fatal("did not grow")
			}
		} else if calls != 1 || err == nil {
			t.Fatal("retried uncertain result", failure)
		}
		if len(namesAt(t, c.staging)) != 0 {
			t.Fatal("leaked failed disk")
		}
	}
}

func TestPreparedParent(t *testing.T) {
	for _, kind := range []string{"prefix", "corrupt", "moved", "missing", "no shrink", "no prefix"} {
		t.Run(kind, func(t *testing.T) {
			c := cacheSetup(t)
			child := global(t, c.root, "child", "FROM sbx/ubuntu:latest")
			publish(t, c.Store, child, "base", "second", "extra")
			if kind == "no prefix" {
				// A managed-parent annotation alone must not select a seed.
				unrelated := global(t, c.root, "child", "FROM alpine")
				publish(t, c.Store, unrelated, "second", "base", "extra")
				idx, err := c.index()
				check(t, err)
				d := lookup(idx, unrelated.Reference())
				d.Annotations[parentKey] = c.pin.Reference
				d.Annotations[parentDigestKey] = string(c.pin.Manifest.Digest)
				write(t, c.Store.dir+"/index.json", string(encoded(t, idx)))
			}
			var parentSize int64
			if kind != "missing" {
				calls := 0
				p, err := c.prepare(t.Context(), c.pin, c.journal, nil, func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
					calls++
					if kind == "no shrink" && calls == 1 {
						return guest.ErrNoSpace
					}
					cleanHeader(t, cfg.Disk)
					parentSize = cfg.Disk.Size
					f, err := os.OpenFile(cfg.Disk.Path, os.O_WRONLY, 0)
					check(t, err)
					_, err = f.WriteAt([]byte("parent"), 8192)
					check(t, err)
					check(t, f.Close())
					return nil
				})
				check(t, err)
				check(t, p.Close())
			}
			parentPath := c.dir + "/rootfs.ext4"
			if kind == "corrupt" {
				check(t, os.Chmod(parentPath, 0600))
				f, err := os.OpenFile(parentPath, os.O_WRONLY, 0)
				check(t, err)
				_, err = f.WriteAt([]byte("damage"), 8192)
				check(t, err)
				check(t, f.Close())
				check(t, os.Chmod(parentPath, 0400))
			}
			if kind == "moved" {
				publish(t, c.Store, c.definition, "replacement")
			}
			pin := pinned(t, c.Store, child)
			p, err := c.prepare(t.Context(), pin, c.journal, nil, func(ctx context.Context, cfg vm.Config, req *wire.Prepare) error {
				if kind == "prefix" || kind == "no shrink" {
					if cfg.Kind != wire.Disk_PARENT || len(req.Layers) != 1 || req.Layers[0].Digest != string(pin.Layers[2].Digest) || !slices.Equal(namesAt(t, cfg.Layers), []string{pin.Layers[2].Digest.Encoded()}) {
						t.Fatal("did not isolate suffix")
					}
					size, _, err := pin.PreparationSize(ctx)
					check(t, err)
					if cfg.Disk.Size < max(size, parentSize) || os.SameFile(stat(t, parentPath), stat(t, cfg.Disk.Path)) {
						t.Error("unsafe parent clone")
					}
					f, err := os.Open(cfg.Disk.Path)
					check(t, err)
					var b [6]byte
					_, err = f.ReadAt(b[:], 8192)
					check(t, err)
					check(t, f.Close())
					if string(b[:]) != "parent" {
						t.Fatal("missing parent content")
					}
				} else if cfg.Kind != wire.Disk_NEW || len(req.Layers) != 3 {
					t.Fatal("reused unavailable or incompatible cache")
				}
				cleanHeader(t, cfg.Disk)
				return nil
			})
			check(t, err)
			check(t, p.Close())
			if kind != "missing" {
				if stat(t, parentPath).Size() != parentSize {
					t.Error("resized published parent")
				}
			}
		})
	}
}

func TestPreparedFence(t *testing.T) {
	c := cacheSetup(t)
	revoked := errors.New("authority revoked")
	ran, held, released := false, false, false
	run := func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
		if held {
			t.Error("fence held through VM")
		}
		cleanHeader(t, cfg.Disk)
		ran = true
		return nil
	}
	reject := func() (func(), error) {
		if !ran {
			t.Error("checked before preparation")
		}
		return nil, revoked
	}
	if p, err := c.prepare(t.Context(), c.pin, c.journal, reject, run); !errors.Is(err, revoked) {
		if p != nil {
			p.Close()
		}
		t.Fatal(err)
	}
	absent(t, c.dir)
	ran = false
	approve := func() (func(), error) {
		if !ran {
			t.Error("fence requested too early")
		}
		held = true
		return func() { stat(t, c.dir); released = true }, nil
	}
	p, err := c.prepare(t.Context(), c.pin, c.journal, approve, run)
	check(t, err)
	check(t, p.Close())
	if !held || !released {
		t.Fatal("publication not fenced")
	}
}

func TestPreparedCommitGuard(t *testing.T) {
	for _, change := range []string{"stage disk", "stage extra", "old target", "busy"} {
		t.Run(change, func(t *testing.T) {
			c := cacheSetup(t)
			c.ready(t, c.pin)
			publish(t, c.Store, c.definition, "new")
			pin := pinned(t, c.Store, c.definition)
			var stage string
			fence := func() (func(), error) {
				switch change {
				case "stage disk":
					path := stage + "/rootfs.ext4"
					check(t, os.Chmod(path, 0600))
					f, err := os.OpenFile(path, os.O_WRONLY, 0)
					check(t, err)
					_, err = f.WriteAt([]byte("corrupt"), 8192)
					check(t, err)
					check(t, f.Close())
					check(t, os.Chmod(path, 0400))
				case "stage extra":
					write(t, stage+"/unknown", "keep")
				case "old target":
					check(t, os.Rename(c.dir, temp(t)+"/old"))
					write(t, c.dir+"/unknown", "keep")
				case "busy":
					holdDisk(t, stage+"/rootfs.ext4")
				}
				return func() {}, nil
			}
			p, err := c.prepare(t.Context(), pin, c.journal, fence, func(_ context.Context, cfg vm.Config, _ *wire.Prepare) error {
				stage = filepath.Dir(cfg.Disk.Path)
				cleanHeader(t, cfg.Disk)
				return nil
			})
			if err == nil {
				p.Close()
				t.Error("committed after proof changed")
			}
			if change == "old target" {
				stat(t, c.dir+"/unknown")
			} else {
				stat(t, stage+"/rootfs.ext4")
			}
		})
	}
}

func TestPreparedFailedStageCleanup(t *testing.T) {
	for _, failure := range []string{"sync", "unformatted"} {
		t.Run(failure, func(t *testing.T) {
			c := cacheSetup(t)
			if failure == "sync" {
				c.sync = func(*os.File) error { return unix.ENOSPC }
			}
			if p, err := c.prepare(t.Context(), c.pin, c.journal, nil, func(context.Context, vm.Config, *wire.Prepare) error {
				if failure == "sync" {
					t.Error("started without durable ownership")
				}
				return nil
			}); err == nil {
				p.Close()
				t.Fatal("accepted failed preparation")
			}
			absent(t, c.dir)
			if len(namesAt(t, c.staging)) != 0 {
				t.Error("retained known detached failed stage")
			}
		})
	}
}

func TestPreparedConfigOnlyChild(t *testing.T) {
	c := cacheSetup(t)
	c.ready(t, c.pin)
	child := global(t, c.root, "child", "FROM sbx/ubuntu:latest\nCMD [\"other\"]")
	in := stage(t, c.Store, child)
	f := fixture(t, in.outputDir, "base", "second")
	f.config.Config.Cmd = []string{"other"}
	check(t, in.Publish(t.Context(), f.finish(t).Digest))
	p, err := c.prepare(t.Context(), pinned(t, c.Store, child), c.journal, nil, func(_ context.Context, cfg vm.Config, req *wire.Prepare) error {
		if cfg.Kind != wire.Disk_PARENT || len(namesAt(t, cfg.Layers)) != 0 || len(req.Layers) != 0 {
			t.Fatal("reapplied parent layers for command-only child")
		}
		return nil
	})
	check(t, err)
	check(t, p.Close())
}

func TestPreparedLayerSource(t *testing.T) {
	c := cacheSetup(t)
	size, required, err := c.pin.PreparationSize(t.Context())
	check(t, err)
	path, err := c.pin.LayerPath(1)
	check(t, err)
	check(t, os.Rename(path, path+".held"))
	write(t, path, "not the approved blob")
	if stage, err := c.newStage(t.Context(), c.pin, storage.FileID{}, size, required); err == nil {
		digest := c.pin.Layers[1].Digest
		if sum(load(t, filepath.Join(stage.dir, "layers", digest.Encoded()))) != digest {
			t.Fatal("staged a replacement for the held layer")
		}
		check(t, stage.discardPartial())
	}
	if len(namesAt(t, c.staging)) != 0 {
		t.Error("leaked partial layer clones")
	}
}

func TestPreparedPin(t *testing.T) {
	for _, change := range []string{"closed", "stale", "modified", "layer alias"} {
		t.Run(change, func(t *testing.T) {
			c := cacheSetup(t)
			switch change {
			case "closed":
				check(t, c.pin.Close())
			case "stale":
				publish(t, c.Store, c.definition, "replacement")
			case "modified":
				c.pin.Layers[0].Digest = c.pin.Layers[1].Digest
			case "layer alias":
				path, err := c.pin.LayerPath(0)
				check(t, err)
				check(t, os.Rename(path, path+".old"))
				check(t, os.Symlink(path+".old", path))
			}
			if p, err := c.prepare(t.Context(), c.pin, c.journal, nil, func(context.Context, vm.Config, *wire.Prepare) error {
				t.Error("started on unverified pin")
				return errors.New("unexpected boot")
			}); err == nil {
				p.Close()
				t.Error("accepted unverified image")
			}
			absent(t, c.dir)
		})
	}
}
