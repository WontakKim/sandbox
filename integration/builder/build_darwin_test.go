//go:build vm_live

package builder_test

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/cmd/host/vm"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func TestPublicBuilds(t *testing.T) {
	home, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	root, err := storage.Init(home)
	check(t, err)
	b := builder.Builder{Home: home, SystemDir: os.Getenv("SBX_TEST_SYSTEM")}
	if b.SystemDir == "" {
		t.Fatal("set SBX_TEST_SYSTEM to the freshly assembled VM directory")
	}
	clean := func(t *testing.T) {
		t.Helper()
		for _, dir := range []string{"cache/staging", "cache/prepared", "state/operations"} {
			entries, err := os.ReadDir(filepath.Join(root, dir))
			check(t, err)
			if len(entries) != 0 {
				t.Fatalf("unexpected residual %s: %v", dir, entries)
			}
		}
	}
	approve := func(context.Context) error { return nil }
	d, err := image.Builtin("ubuntu")
	check(t, err)
	base, err := b.Resolve(t.Context(), builder.Request{Definition: d, Explicit: true, Recheck: approve})
	check(t, err)
	defer base.Close()
	if base.Reference != "builtin/ubuntu" || !slices.Equal(base.Config.Config.Cmd, []string{"/bin/bash"}) || len(base.Layers) == 0 || base.InputDigest != d.InputDigest("") {
		t.Fatal("unexpected published Ubuntu image")
	}
	t.Logf("verified %s %s (%d layers)", base.Reference, base.Manifest.Digest, len(base.Layers))
	clean(t)
	t.Run("workspace", func(t *testing.T) {
		journal, err := state.Open(home)
		check(t, err)
		w, err := journal.Resolve(t.TempDir())
		check(t, err)
		info, err := os.Stat(w.Path)
		check(t, err)
		dir := w.Path + "/.sbx"
		check(t, os.Mkdir(dir, 0700))
		check(t, os.WriteFile(dir+"/file", []byte("approved"), 0600))
		capture := func(command string) *image.Definition {
			check(t, os.WriteFile(dir+"/Containerfile", []byte("FROM sbx/ubuntu:latest\nCOPY file /tmp/data\nRUN "+command+"\n"), 0600))
			d, err := image.CaptureWorkspace(w.Path, info, w.ID)
			check(t, err)
			return d
		}
		seen := make(map[storage.FileID]bool)
		checkDisk := func() storage.Disk {
			paths, err := filepath.Glob(root + "/cache/staging/build-*/build.ext4")
			check(t, err)
			if len(paths) != 1 {
				t.Fatalf("expected one build disk, got %d", len(paths))
			}
			d, err := storage.InspectDisk(paths[0])
			check(t, err)
			return d
		}
		r := builder.Request{Definition: capture(`grep -qx approved /tmp/data`), Recheck: approve}
		r.Fence = func(context.Context) (func(), error) {
			disk := checkDisk()
			check(t, vm.CheckDetached(disk))
			if seen[disk.ID] {
				t.Fatal("reused build disk")
			}
			seen[disk.ID] = true
			return func() {}, nil
		}
		child, err := b.Resolve(t.Context(), r)
		check(t, err)
		defer child.Close()
		if child.ParentDigest != base.Manifest.Digest || len(child.Layers) <= len(base.Layers) || !slices.Equal(child.Config.Config.Cmd, base.Config.Config.Cmd) {
			t.Fatal("child did not inherit approved Ubuntu")
		}
		clean(t)
		// Reuse must work without any boot files.
		cached, err := (builder.Builder{Home: home}).Resolve(t.Context(), r)
		check(t, err)
		check(t, cached.Close())
		if cached.Manifest.Digest != child.Manifest.Digest {
			t.Fatal("replaced current image on reuse")
		}
		r.Explicit = true
		explicit, err := b.Resolve(t.Context(), r)
		check(t, err)
		check(t, explicit.Close())
		if len(seen) != 2 {
			t.Fatal("explicit build skipped a solve")
		}
		clean(t)
		denied := errors.New("test approval withdrawn")
		r.Recheck = func(context.Context) error {
			pending, err := os.ReadDir(root + "/state/operations")
			check(t, err)
			if len(pending) > 0 {
				if !errors.Is(vm.CheckDetached(checkDisk()), vm.ErrDiskInUse) {
					t.Fatal("missing recheck with live builder before solve")
				}
				return denied
			}
			return nil
		}
		if _, err := b.Resolve(t.Context(), r); !errors.Is(err, denied) {
			t.Fatalf("did not honor recheck: %v", err)
		}
		clean(t)
		r.Recheck = approve
		r.Definition = capture("false private-marker")
		_, solveErr := b.Resolve(t.Context(), r)
		if solveErr == nil {
			t.Fatal("failing RUN instruction was accepted")
		}
		if !errors.Is(solveErr, builder.ErrSolve) {
			t.Fatal("expected a worker solve failure, not a setup or publication error")
		}
		if strings.Contains(solveErr.Error(), "private-marker") {
			t.Error("failed solve disclosed command text")
		}
		store, err := image.Open(root)
		check(t, err)
		preserved, err := store.Pin(t.Context(), child.Reference)
		check(t, err)
		check(t, preserved.Close())
		if preserved.Manifest.Digest != explicit.Manifest.Digest || len(seen) != 2 {
			t.Fatal("failed solve damaged the previous image")
		}
		clean(t)
	})
	for _, name := range []string{"claude", "codex", "pi"} {
		t.Run(name, func(t *testing.T) {
			d, err := image.Builtin(name)
			check(t, err)
			p, err := b.Resolve(t.Context(), builder.Request{Definition: d, Explicit: true, Recheck: approve})
			check(t, err)
			defer p.Close()
			if p.ParentDigest != base.Manifest.Digest || p.InputDigest != d.InputDigest(base.Manifest.Digest) || !slices.Equal(p.Config.Config.Cmd, []string{name}) || len(p.Layers) <= len(base.Layers) {
				t.Fatal("unexpected builtin image", name)
			}
			for i, layer := range base.Layers {
				if layer.Digest != p.Layers[i].Digest {
					t.Fatal("parent layer not shared", i)
				}
			}
			t.Logf("verified %s %s (%d layers)", p.Reference, p.Manifest.Digest, len(p.Layers))
			clean(t)
		})
	}
}
