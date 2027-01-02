package builder

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/opencontainers/go-digest"
	"github.com/opencontainers/image-spec/specs-go"
	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/image"
	"sbx/cmd/host/storage"
	"sbx/proto/host"
)

// A tiny worker export with an empty tar layer. Production Host verification,
// publication and pinning run unchanged.
func export(t *testing.T, in *image.Inputs, command, marker string) digest.Digest {
	t.Helper()
	write := func(media string, data []byte) oci.Descriptor {
		d := oci.Descriptor{MediaType: media, Digest: digest.FromBytes(data), Size: int64(len(data))}
		check(t, content.WriteBlob(t.Context(), in.Output, d.Digest.String(), bytes.NewReader(data), d))
		return d
	}
	layer := write(oci.MediaTypeImageLayer, make([]byte, 1024))
	config, err := json.Marshal(oci.Image{
		Platform: oci.Platform{OS: "linux", Architecture: "arm64"},
		Config:   oci.ImageConfig{User: "sandbox", Env: []string{"HOME=/home/sandbox", "PATH=/bin", "MARKER=" + marker}, Cmd: []string{command}},
		RootFS:   oci.RootFS{Type: "layers", DiffIDs: []digest.Digest{layer.Digest}},
	})
	check(t, err)
	manifest, err := json.Marshal(oci.Manifest{Versioned: specs.Versioned{SchemaVersion: 2}, MediaType: oci.MediaTypeImageManifest, Config: write(oci.MediaTypeImageConfig, config), Layers: []oci.Descriptor{layer}})
	check(t, err)
	return write(oci.MediaTypeImageManifest, manifest).Digest
}

func allow(context.Context) error { return nil }

func TestBuildMilestones(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	d, err := image.Builtin("ubuntu")
	check(t, err)
	for _, interrupt := range []bool{true, false} {
		synctest.Test(t, func(t *testing.T) {
			var phases []host.BuildProgress_Phase
			start := time.Now()
			r := Request{Definition: d, Explicit: true, Recheck: func(context.Context) error {
				if len(phases) > 0 && phases[len(phases)-1] == host.BuildProgress_QUEUE {
					t.Error("still waiting for the builder during admission checks")
				}
				return nil
			}, Progress: func(p *host.BuildProgress) {
				if p.Parent || time.Duration(p.ElapsedNanos) != time.Since(start) {
					t.Errorf("wrong role or time at %v: %v", time.Since(start), p)
				}
				phases = append(phases, p.Phase)
			}}
			pin, err := b.resolve(t.Context(), r, func(_ context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
				if len(phases) == 0 || phases[len(phases)-1] != host.BuildProgress_SOLVE {
					t.Fatalf("no active solve while worker running: %v", phases)
				}
				time.Sleep(3 * time.Second)
				if interrupt {
					return "", context.Canceled
				}
				return export(t, in, "/bin/bash", "private"), nil
			})
			want := []host.BuildProgress_Phase{host.BuildProgress_QUEUE, host.BuildProgress_CHECK, host.BuildProgress_INPUTS, host.BuildProgress_SOLVE}
			if interrupt {
				if !errors.Is(err, context.Canceled) {
					t.Fatal(err)
				}
			} else {
				check(t, err)
				check(t, pin.Close())
				want = append(want, host.BuildProgress_VERIFY, host.BuildProgress_PUBLISH, host.BuildProgress_BUILT)
			}
			if !slices.Equal(phases, want) {
				t.Fatalf("build phases %v, want %v", phases, want)
			}
		})
	}
}

func TestRevalidateAfterWaiting(t *testing.T) {
	for _, mode := range []string{"published", "revoked"} {
		t.Run(mode, func(t *testing.T) {
			b := Builder{Home: t.TempDir()}
			q, err := acquire(t.Context(), b.Home)
			check(t, err)
			d, err := image.Builtin("ubuntu")
			check(t, err)
			store, err := image.Open(q.root)
			check(t, err)
			build, err := store.Select(t.Context(), d)
			check(t, err)
			defer build.Close()
			s, err := q.createStage()
			check(t, err)
			in, err := build.Stage(s.data(), nil)
			check(t, err)
			id := export(t, in, "/bin/bash", "first")
			synctest.Test(t, func(t *testing.T) {
				withdraw := make(chan struct{})
				var grant error
				revoked := errors.New("approval withdrawn while queued")
				result := make(chan error, 1)
				var latest atomic.Pointer[host.BuildProgress]
				go func() {
					r := Request{Definition: d, Progress: latest.Store, Recheck: func(context.Context) error {
						select {
						case <-withdraw:
							return revoked
						default:
							return nil
						}
					}}
					pin, err := b.resolve(t.Context(), r, func(context.Context, *queue, stage, *image.Inputs, func(context.Context) error, func(uint32)) (digest.Digest, error) {
						return "", errors.New("started a stale automatic build")
					})
					if err == nil {
						err = pin.Close()
						if pin.Manifest.Digest != id {
							err = errors.New("wrong queued result")
						}
					}
					result <- err
				}()
				synctest.Wait()
				select {
				case err := <-result:
					t.Fatalf("did not wait for owner: %v", err)
				default:
				}
				if phase := latest.Load().GetPhase(); phase != host.BuildProgress_QUEUE {
					t.Errorf("waiting for builder: %v", phase)
				}
				check(t, in.Publish(t.Context(), id))
				check(t, q.discard(t.Context(), s))
				if mode == "revoked" {
					close(withdraw)
					grant = revoked
				}
				check(t, q.lock.Close())
				if err := <-result; !errors.Is(err, grant) {
					t.Fatalf("queued result: %v, want %v", err, grant)
				}
				phase := latest.Load().GetPhase()
				if (phase == host.BuildProgress_REUSED) != (mode == "published") || phase == host.BuildProgress_BUILT {
					t.Errorf("%s reported %v", mode, phase)
				}
			})
		})
	}
}

func TestGlobalRequiresExplicitBuild(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	root, err := storage.Init(b.Home)
	check(t, err)
	capture := func(name, recipe string) *image.Definition {
		dir := filepath.Join(root, "images/global", name)
		check(t, os.MkdirAll(dir, 0700))
		check(t, os.WriteFile(dir+"/Containerfile", []byte(recipe), 0600))
		d, err := image.CaptureNamed(root, name)
		check(t, err)
		return d
	}
	d := capture("base", "FROM ubuntu:24.04\n")
	child := capture("child", "FROM sbx/base:latest\n")
	var reused []bool
	r := Request{Definition: child, Explicit: true, Recheck: allow, Progress: func(p *host.BuildProgress) {
		if p.Phase == host.BuildProgress_REUSED {
			reused = append(reused, p.Parent)
		}
	}}
	solves := 0
	run := func(_ context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
		solves++
		return export(t, in, "/bin/bash", "parent"), nil
	}
	if _, err := b.resolve(t.Context(), r, run); err == nil || solves != 0 {
		t.Fatal("implicitly built missing global parent")
	}
	r.Definition = d
	p, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, p.Close())
	r.Definition = capture("base", "FROM ubuntu:24.04\nRUN false\n")
	r.Explicit = false
	selected, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, selected.Close())
	if solves != 1 || selected.InputDigest != p.InputDigest {
		t.Fatal("implicitly refreshed edited global recipe")
	}
	r.Explicit = true
	r.Definition = child
	c, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, c.Close())
	if solves != 2 || c.ParentDigest != p.Manifest.Digest {
		t.Fatal("did not consume published global parent")
	}
	if !slices.Equal(reused, []bool{false, true}) {
		t.Errorf("expected reuse of published target then verified parent, got parent flags %v", reused)
	}
}

func TestPublicationAuthority(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	project, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	check(t, os.Mkdir(project+"/.sbx", 0700))
	check(t, os.WriteFile(project+"/.sbx/Containerfile", []byte("FROM ubuntu:24.04\n"), 0600))
	info, err := os.Stat(project)
	check(t, err)
	d, err := image.CaptureWorkspace(project, info, strings.Repeat("1", 64))
	check(t, err)
	root, err := storage.Init(b.Home)
	check(t, err)
	store, err := image.Open(root)
	check(t, err)
	var fenced, checked bool
	revoked := errors.New("revoked")
	mode := "initial"
	r := Request{Definition: d, Explicit: true, DownloadCA: []byte("not allowed")}
	attempts := 0
	run := func(ctx context.Context, q *queue, s stage, in *image.Inputs, recheck func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
		attempts++
		if fenced || len(in.DownloadCA) > 0 {
			t.Fatal("unexpected fence or CA during solve")
		}
		check(t, recheck(ctx))
		if mode == "interrupted" {
			return "", context.Canceled
		}
		id := export(t, in, "/bin/bash", mode)
		if mode == "wrong digest" {
			id = digest.FromString("wrong")
		}
		if mode == "attached" {
			holder, err := storage.TryLock(s.Disk.Path)
			check(t, err)
			t.Cleanup(func() { check(t, holder.Close()) })
		}
		return id, nil
	}
	if _, err := b.resolve(t.Context(), r, run); err == nil || attempts != 0 {
		t.Fatal("accepted missing authority")
	}
	r.Recheck = func(context.Context) error {
		if fenced {
			checked = true
			if mode == "revoked" {
				return revoked
			}
		}
		return nil
	}
	if _, err := b.resolve(t.Context(), r, run); err == nil || attempts != 0 {
		t.Fatal("workspace publication requires a revocation fence")
	}
	var visible digest.Digest
	r.Fence = func(ctx context.Context) (func(), error) {
		fenced = true
		return func() {
			fenced = false
			p, err := store.Pin(ctx, d.Reference())
			check(t, err)
			visible = p.Manifest.Digest
			check(t, p.Close())
		}, nil
	}
	previous, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, previous.Close())
	if !checked || fenced || visible != previous.Manifest.Digest {
		t.Fatal("publication outside final authority fence")
	}
	for _, failure := range []string{"interrupted", "wrong digest", "revoked", "attached"} {
		mode = failure
		before := attempts
		_, err := b.resolve(t.Context(), r, run)
		if err == nil || mode == "revoked" && !errors.Is(err, revoked) || attempts != before+1 || fenced {
			t.Fatal("failed build accepted, retried, or not released", mode, err)
		}
		p, err := store.Pin(t.Context(), d.Reference())
		check(t, err)
		check(t, p.Close())
		if p.Manifest.Digest != previous.Manifest.Digest {
			t.Fatal("prior image replaced", mode)
		}
		entries, err := os.ReadDir(root + "/cache/staging")
		check(t, err)
		if mode == "attached" {
			if len(entries) != 1 {
				t.Fatal("removed attached stage")
			}
			if _, err := storage.InspectDisk(root + "/cache/staging/" + entries[0].Name() + "/build.ext4"); err != nil {
				t.Fatal(err)
			}
		} else if len(entries) != 0 {
			t.Fatal("failed solve left temporary data", mode)
		}
	}
}

func TestAutomaticAndExplicit(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	d, err := image.Builtin("codex")
	check(t, err)
	r := Request{Definition: d, Recheck: allow, DownloadCA: []byte("approved")}
	var order []string
	marker := "base"
	run := func(ctx context.Context, q *queue, s stage, in *image.Inputs, recheck func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
		check(t, recheck(ctx))
		if in.ParentName == "" {
			if len(in.DownloadCA) != 0 {
				t.Fatal("Ubuntu received the download CA")
			}
			order = append(order, "ubuntu")
			return export(t, in, "/bin/bash", marker), nil
		}
		if string(in.DownloadCA) != "approved" {
			t.Fatal("missing authorized download CA")
		}
		if in.ParentName != "ubuntu" || in.ParentDigest == "" {
			t.Fatal("wrong parent", in.ParentName)
		}
		order = append(order, "codex")
		return export(t, in, "codex", "agent"), nil
	}
	for i, explicit := range []bool{false, false, true} {
		r.Explicit = explicit
		var parent, target host.BuildProgress_Phase
		r.Progress = func(p *host.BuildProgress) {
			if p.Parent {
				parent = p.Phase
			} else {
				target = p.Phase
			}
			if i == 1 && p.Phase != host.BuildProgress_CHECK && p.Phase != host.BuildProgress_REUSED {
				t.Errorf("reported build on reuse: %v", p)
			}
		}
		pin, err := b.resolve(t.Context(), r, run)
		check(t, err)
		if i == 0 && (parent != host.BuildProgress_BUILT || target != host.BuildProgress_BUILT) ||
			i == 1 && target != host.BuildProgress_REUSED ||
			i == 2 && (parent != host.BuildProgress_REUSED || target != host.BuildProgress_BUILT) {
			t.Errorf("resolution %d: parent %v, target %v", i, parent, target)
		}
		if pin.Reference != "builtin/codex" || pin.Parent != "builtin/ubuntu" {
			t.Fatal("wrong pin", pin.Reference, pin.Parent)
		}
		check(t, pin.Close())
	}
	if strings.Join(order, ",") != "ubuntu,codex,codex" {
		t.Fatal("wrong solve order", order)
	}
	root, err := storage.Init(b.Home)
	check(t, err)
	for _, dir := range []string{"cache/prepared", "cache/staging", "state/operations"} {
		entries, err := os.ReadDir(filepath.Join(root, dir))
		check(t, err)
		if len(entries) != 0 {
			t.Fatal("unexpected state", dir, entries)
		}
	}
	marker = "new-base"
	r.Definition, err = image.Builtin("ubuntu")
	check(t, err)
	base, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, base.Close())
	r.Definition, r.Explicit = d, false
	updated, err := b.resolve(t.Context(), r, run)
	check(t, err)
	check(t, updated.Close())
	if strings.Join(order, ",") != "ubuntu,codex,codex,ubuntu,codex" || updated.ParentDigest != base.Manifest.Digest {
		t.Fatal("did not refresh after parent replacement", order)
	}
	q := newTestQueue(t, b.Home)
	ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
	defer cancel()
	r.Explicit = false
	pin, err := b.resolve(ctx, r, run)
	check(t, err)
	check(t, pin.Close())
	check(t, q.lock.Check())
	r.Explicit = true
	ctx, cancel = context.WithTimeout(t.Context(), 50*time.Millisecond)
	defer cancel()
	if _, err := b.resolve(ctx, r, run); !errors.Is(err, context.DeadlineExceeded) || len(order) != 5 {
		t.Fatal("busy builder did not serialize or cancel", err, order)
	}
}
