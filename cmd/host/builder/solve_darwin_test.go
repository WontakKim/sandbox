package builder

import (
	"context"
	"errors"
	"io"
	"os"
	"testing"
	"testing/synctest"
	"time"

	"github.com/containerd/containerd/v2/core/content"
	"github.com/containerd/containerd/v2/plugins/content/local"
	"github.com/moby/buildkit/session/secrets"
	"github.com/opencontainers/go-digest"

	"sbx/cmd/host/image"
	"sbx/cmd/host/storage"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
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
	previous, err := b.resolve(t.Context(), r, func(_ context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error) (digest.Digest, error) {
		return export(t, in, "/bin/bash", "published"), nil
	})
	check(t, err)
	check(t, previous.Close())

	synctest.Test(t, func(t *testing.T) {
		// Supply the real Close result at the runner boundary, without a VM or BuildKit.
		var closeErr error
		pin, err := b.resolve(t.Context(), r, func(ctx context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error) (digest.Digest, error) {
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
