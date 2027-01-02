package builder

import (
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
	check(t, os.WriteFile(dir+"/Containerfile", []byte("FROM ubuntu:24.04\nCOPY source /data\n"), 0600))
	check(t, os.WriteFile(dir+"/source", []byte("captured"), 0600))
	check(t, os.WriteFile(dir+"/other", []byte("excluded"), 0600))
	d, err := image.CaptureNamed(root, "tool")
	check(t, err)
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
	for _, mount := range opt.LocalMounts {
		if r, err := mount.Open("../private"); err == nil {
			r.Close()
			t.Fatal("mount escaped the captured context")
		}
		r, err := mount.Open("source")
		check(t, err)
		data, err := io.ReadAll(r)
		check(t, err)
		check(t, r.Close())
		if string(data) != "captured" {
			t.Fatal("not the captured source")
		}
		if r, err := mount.Open("other"); err == nil {
			r.Close()
			t.Fatal("unapproved file exposed")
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
			t.Fatal("allowed publication with active export writer")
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

func TestStalledWriterBlocksPublicationNotQueue(t *testing.T) {
	output, err := local.NewStore(t.TempDir())
	check(t, err)
	in := &image.Inputs{Output: output, ContextDir: t.TempDir()}
	synctest.Test(t, func(t *testing.T) {
		opt, err := solveOptions(in)
		check(t, err)
		w, err := opt.Exports[0].OutputStore.Writer(t.Context(), content.WithRef("stalled"))
		check(t, err)
		defer w.Close()
		closed := make(chan error, 1)
		go func() { closed <- opt.Close() }()
		select {
		case err := <-closed:
			if err == nil {
				t.Fatal("unsafe to publish while stalled")
			}
		case <-time.After(time.Hour):
			t.Fatal("stalled export can wedge the build queue indefinitely")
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
