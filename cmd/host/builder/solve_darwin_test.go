package builder

import (
	"context"
	"errors"
	"io"
	"os"
	"slices"
	"strconv"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/moby/buildkit/client"
	"github.com/moby/buildkit/client/llb"
	"github.com/moby/buildkit/session/secrets"
	"github.com/opencontainers/go-digest"

	"sbx/cmd/host/image"
	"sbx/cmd/host/storage"
	"sbx/proto/host"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestSolveActivity(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	d, err := image.Builtin("codex")
	check(t, err)
	synctest.Test(t, func(t *testing.T) {
		start := time.Now()
		var phase host.BuildProgress_Phase
		var parent bool
		type sample struct {
			parent    bool
			completed uint32
		}
		var samples []sample
		r := Request{Definition: d, Recheck: allow, Progress: func(p *host.BuildProgress) {
			if p.CompletedVertices == 0 {
				phase, parent = p.Phase, p.Parent
				return
			}
			if phase != host.BuildProgress_SOLVE || p.Phase != phase || p.Parent != parent || time.Duration(p.ElapsedNanos) != time.Since(start) {
				t.Errorf("detail outside the current solve: %v", p)
			}
			samples = append(samples, sample{p.Parent, p.CompletedVertices})
		}}
		pin, err := b.resolve(t.Context(), r, func(ctx context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, report func(uint32)) (digest.Digest, error) {
			solve := func(_ context.Context, _ *llb.Definition, _ client.SolveOpt, status chan *client.SolveStatus) (*client.SolveResponse, error) {
				if status == nil {
					t.Fatal("solve did not request status")
				}
				defer close(status)
				now := time.Now()
				status <- &client.SolveStatus{Vertexes: []*client.Vertex{{Digest: digest.FromString(in.ParentName), Completed: &now}}}
				time.Sleep(2 * time.Second)
				command := "/bin/bash"
				if in.ParentName != "" {
					command = "codex"
				}
				id := export(t, in, command, "fixture")
				return &client.SolveResponse{ExporterResponse: map[string]string{"containerimage.digest": id.String()}}, nil
			}
			return solveImage(ctx, solve, client.SolveOpt{}, report)
		})
		check(t, err)
		check(t, pin.Close())
		if !slices.Equal(samples, []sample{{true, 1}, {false, 1}}) {
			t.Fatalf("expected one completion each for parent and target, got %v", samples)
		}
	})
}

func TestSolveActivityCompletions(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		var completed uint32
		solve := func(_ context.Context, _ *llb.Definition, _ client.SolveOpt, status chan *client.SolveStatus) (*client.SolveResponse, error) {
			defer close(status)
			now := time.Now()
			const unsafe = "private command\x1b[2J"
			active := digest.FromString("active")
			status <- &client.SolveStatus{
				Vertexes: []*client.Vertex{{Digest: active, Started: &now},
					{Digest: digest.FromString("failed"), Completed: &now, Error: unsafe}, {Completed: &now}},
				Statuses: []*client.VertexStatus{{ID: unsafe, Name: unsafe, Completed: &now}},
				Logs:     []*client.VertexLog{{Data: []byte(unsafe)}},
				Warnings: []*client.VertexWarning{{Short: []byte(unsafe)}},
			}
			time.Sleep(2 * time.Second)
			synctest.Wait()
			if completed != 0 {
				t.Fatalf("reported %d completions without a successful vertex", completed)
			}

			first := client.Vertex{Digest: digest.FromString("first"), Name: unsafe, Completed: &now}
			cached := &client.Vertex{Digest: digest.FromString("cached"), Cached: true, Completed: &now}
			status <- &client.SolveStatus{Vertexes: []*client.Vertex{&first, cached, cached}}
			time.Sleep(2 * time.Second)
			synctest.Wait()
			if completed != 2 {
				t.Fatalf("expected two distinct completions including the cache hit, got %d", completed)
			}

			replay := first
			status <- &client.SolveStatus{Vertexes: []*client.Vertex{&replay, {Digest: active, Completed: &now}}}
			time.Sleep(2 * time.Second)
			return &client.SolveResponse{}, nil
		}
		_, err := solveImage(t.Context(), solve, client.SolveOpt{}, func(n uint32) {
			if n <= completed {
				t.Errorf("completion count did not advance: %d to %d", completed, n)
			}
			completed = n
		})
		check(t, err)
		if completed != 3 {
			t.Fatalf("only the active vertex was newly completed; expected three completions, got %d", completed)
		}
	})
}

func TestSolveActivityBurst(t *testing.T) {
	const updates = 10_000
	for _, distinct := range []int{100, updates} {
		synctest.Test(t, func(t *testing.T) {
			solve := func(_ context.Context, _ *llb.Definition, _ client.SolveOpt, status chan *client.SolveStatus) (*client.SolveResponse, error) {
				defer close(status)
				now := time.Now()
				for i := range updates {
					id := digest.FromString(strconv.Itoa(i % distinct))
					cached := &client.Vertex{Digest: id, Cached: true, Completed: &now}
					status <- &client.SolveStatus{Vertexes: []*client.Vertex{cached, cached}}
				}
				time.Sleep(2 * time.Second)
				return &client.SolveResponse{}, nil
			}
			var counts []uint32
			_, err := solveImage(t.Context(), solve, client.SolveOpt{}, func(n uint32) { counts = append(counts, n) })
			check(t, err)
			if len(counts) == 0 {
				t.Fatalf("no progress for %d distinct completions", distinct)
			}
			var previous uint32
			for _, n := range counts {
				if n <= previous || int(n) > distinct {
					t.Fatalf("invalid progress for %d distinct completions: %d to %d", distinct, previous, n)
				}
				previous = n
			}
			// A bounded observer may stop counting before the burst ends.
			if len(counts) >= int(previous) {
				t.Fatalf("got %d reports for %d observed completions without coalescing", len(counts), previous)
			}
		})
	}
}

func TestSolveActivityCanceled(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		const private = "private solve diagnostics"
		solve := func(_ context.Context, _ *llb.Definition, _ client.SolveOpt, status chan *client.SolveStatus) (*client.SolveResponse, error) {
			defer close(status)
			cancel()
			now := time.Now()
			for range 100 {
				select {
				case status <- &client.SolveStatus{Vertexes: []*client.Vertex{{Digest: digest.FromString(private), Completed: &now}}}:
				case <-time.After(time.Second):
					t.Fatal("cancellation stopped the status drain")
				}
			}
			time.Sleep(2 * time.Second)
			return nil, errors.New(private)
		}
		_, err := solveImage(ctx, solve, client.SolveOpt{}, func(uint32) { t.Error("reported progress after cancellation") })
		if !errors.Is(err, context.Canceled) || !errors.Is(err, ErrSolve) || strings.Contains(err.Error(), private) {
			t.Fatalf("expected sanitized cancellation, got %v", err)
		}
	})
}

func TestPublicSolveInputs(t *testing.T) {
	root, err := storage.Init(t.TempDir())
	check(t, err)
	store, err := image.Open(root)
	check(t, err)
	dir := root + "/images/global/tool"
	check(t, os.MkdirAll(dir, 0700))
	const recipe = "FROM ubuntu:24.04\nCOPY source /data\n"
	check(t, os.WriteFile(dir+"/Containerfile", []byte(recipe), 0600))
	check(t, os.WriteFile(dir+"/source", []byte("captured"), 0600))
	check(t, os.WriteFile(dir+"/other", []byte("excluded"), 0600))
	d, err := image.CaptureNamed(root, "tool")
	check(t, err)
	check(t, os.WriteFile(dir+"/Containerfile", []byte("FROM ubuntu:24.04\nCOPY source /changed\n"), 0600))
	check(t, os.WriteFile(dir+"/source", []byte("changed"), 0600))
	build, err := store.Select(t.Context(), d)
	check(t, err)
	defer build.Close()
	in, err := build.Stage(root+"/cache/staging", []byte("not for this definition"))
	check(t, err)
	opt, err := solveOptions(in)
	check(t, err)
	defer opt.Close()
	if opt.Frontend != "dockerfile.v0" || opt.FrontendAttrs["filename"] != "Containerfile" || opt.FrontendAttrs["platform"] != "linux/arm64" {
		t.Fatal("wrong frontend or target")
	}
	if len(opt.LocalMounts) != 2 || opt.LocalMounts["dockerfile"] == nil || opt.LocalMounts["context"] == nil || len(opt.Session)+len(opt.OCIStores)+len(opt.CacheImports)+len(opt.CacheExports)+len(opt.AllowedEntitlements) != 0 {
		t.Fatal("unexpected session or build access")
	}
	if _, bypass := opt.FrontendAttrs["no-cache"]; bypass {
		t.Fatal("disabled within-build cache")
	}
	check(t, os.WriteFile(root+"/cache/staging/private", []byte("excluded"), 0600))
	for _, input := range []struct{ mount, path, want string }{
		{"dockerfile", "Containerfile", recipe},
		{"context", "source", "captured"},
	} {
		mount := opt.LocalMounts[input.mount]
		r, err := mount.Open(input.path)
		check(t, err)
		data, err := io.ReadAll(r)
		check(t, r.Close())
		check(t, err)
		if string(data) != input.want {
			t.Fatalf("%s mount did not serve the captured %s", input.mount, input.path)
		}
		for _, path := range []string{"../private", "other"} {
			if r, err := mount.Open(path); err == nil {
				r.Close()
				t.Fatalf("%s mount exposed %q", input.mount, path)
			}
		}
	}
	if len(opt.Exports) != 1 || opt.Exports[0].Type != "oci" || opt.Exports[0].Attrs["tar"] != "false" || opt.Exports[0].OutputStore == nil || opt.Exports[0].OutputDir != "" || opt.Exports[0].Output != nil {
		t.Fatal("expected direct private OCI export")
	}
}

func TestCloseDrainsOutput(t *testing.T) {
	output, err := local.NewStore(t.TempDir())
	check(t, err)
	in := &image.Inputs{Output: output, ContextDir: t.TempDir()}
	synctest.Test(t, func(t *testing.T) {
		opt, err := solveOptions(in)
		check(t, err)
		store := opt.Exports[0].OutputStore
		w, err := store.Writer(t.Context(), content.WithRef("export"))
		check(t, err)
		defer w.Close()
		closed := make(chan error, 1)
		go func() { closed <- opt.Close() }()
		synctest.Wait()
		select {
		case <-closed:
			t.Fatal("Close returned before the active export writer drained")
		default:
		}
		check(t, w.Close())
		check(t, <-closed)
		if late, err := store.Writer(t.Context(), content.WithRef("late")); err == nil {
			late.Close()
			t.Fatal("new writer after solve session closed")
		}
	})
}

func TestStalledWriterPreservesImageAndReleasesQueueLock(t *testing.T) {
	b := Builder{Home: t.TempDir()}
	d, err := image.Builtin("ubuntu")
	check(t, err)
	r := Request{Definition: d, Explicit: true, Recheck: allow}
	previous, err := b.resolve(t.Context(), r, func(_ context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
		return export(t, in, "/bin/bash", "published"), nil
	})
	check(t, err)
	check(t, previous.Close())

	synctest.Test(t, func(t *testing.T) {
		// Supply the real Close result at the runner boundary, without a VM or BuildKit.
		var closeErr error
		pin, err := b.resolve(t.Context(), r, func(ctx context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
			id := export(t, in, "/bin/bash", "replacement")
			if id == previous.Manifest.Digest {
				t.Fatal("replacement must be distinguishable from the published image")
			}
			opt, err := solveOptions(in)
			check(t, err)
			w, err := opt.Exports[0].OutputStore.Writer(ctx, content.WithRef("stalled"))
			check(t, err)
			t.Cleanup(func() { check(t, w.Close()) })
			closed := make(chan error, 1)
			go func() { closed <- opt.Close() }()
			select {
			case closeErr = <-closed:
			case <-time.After(time.Hour):
				t.Fatal("Close did not return with a stalled export writer")
			}
			return id, closeErr
		})
		if pin != nil {
			pin.Close()
			t.Fatal("received an image pin for a stalled export")
		}
		if !errors.Is(closeErr, errRecovery) || !errors.Is(err, errRecovery) {
			t.Fatalf("expected recovery errors from Close and resolve, got %v and %v", closeErr, err)
		}

		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		q, err := acquire(ctx, b.Home)
		check(t, err)
		check(t, q.lock.Close())
		store, err := image.Open(q.root)
		check(t, err)
		current, err := store.Pin(t.Context(), d.Reference())
		check(t, err)
		check(t, current.Close())
		if current.Manifest.Digest != previous.Manifest.Digest {
			t.Fatal("stalled export replaced the published image")
		}
	})
}

func TestManagedSolveInputs(t *testing.T) {
	ctx := t.Context()
	parent, err := local.NewStore(t.TempDir())
	check(t, err)
	output, err := local.NewStore(t.TempDir())
	check(t, err)
	id := digest.FromString("approved")
	in := &image.Inputs{ParentName: "ubuntu", ParentDigest: id, Parent: parent, Output: output, ContextDir: t.TempDir(), DownloadCA: []byte("synthetic CA")}
	opt, err := solveOptions(in)
	check(t, err)
	defer opt.Close()
	if len(opt.OCIStores) != 1 || opt.OCIStores["parent"] == nil || opt.FrontendAttrs["context:sbx/ubuntu"] != "oci-layout:parent@"+id.String() {
		t.Fatal("managed parent not pinned to private content store")
	}
	if w, err := opt.OCIStores["parent"].Writer(ctx, content.WithRef("write")); err == nil {
		w.Close()
		t.Fatal("approved parent writable")
	}
	if len(opt.Session) != 1 {
		t.Fatal("expected only a download CA provider")
	}
	provider := opt.Session[0].(secrets.SecretsServer)
	ca, err := provider.GetSecret(ctx, &secrets.GetSecretRequest{ID: "sbx-download-ca"})
	check(t, err)
	if string(ca.Data) != "synthetic CA" {
		t.Fatal("did not supply approved CA")
	}
	t.Setenv("UNAPPROVED", "private")
	if _, err := provider.GetSecret(ctx, &secrets.GetSecretRequest{ID: "UNAPPROVED"}); err == nil {
		t.Fatal("unexpected host secret access")
	}
}
