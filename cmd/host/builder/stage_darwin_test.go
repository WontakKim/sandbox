package builder

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	"github.com/opencontainers/go-digest"
	"golang.org/x/sys/unix"

	"sbx/cmd/host/image"
	"sbx/cmd/host/storage"
)

func newTestQueue(t *testing.T, home string) *queue {
	t.Helper()
	q, err := acquire(t.Context(), home)
	check(t, err)
	t.Cleanup(func() { check(t, q.lock.Close()) })
	return q
}

func TestRecoverInterruptedStage(t *testing.T) {
	if home := os.Getenv("SBX_TEST_ABANDON_BUILDER"); home != "" {
		q := newTestQueue(t, home)
		_, err := q.createStage()
		check(t, err)
		return
	}
	home := t.TempDir()
	b := Builder{Home: home}
	d, err := image.Builtin("ubuntu")
	check(t, err)
	p, err := b.resolve(t.Context(), Request{Definition: d, Recheck: allow}, func(_ context.Context, _ *queue, _ stage, in *image.Inputs, _ func(context.Context) error, _ func(uint32)) (digest.Digest, error) {
		return export(t, in, "/bin/bash", "published"), nil
	})
	check(t, err)
	check(t, p.Close())
	cmd := exec.CommandContext(t.Context(), os.Args[0], "-test.run=^TestRecoverInterruptedStage$")
	cmd.Env = append(os.Environ(), "SBX_TEST_ABANDON_BUILDER="+home)
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("abandon empty stage: %v: %s", err, output)
	}
	root, err := storage.Init(home)
	check(t, err)
	staging := root + "/cache/staging"
	dirs, err := os.ReadDir(staging)
	check(t, err)
	if len(dirs) != 1 {
		t.Fatal("expected abandoned stage")
	}
	check(t, os.Mkdir(staging+"/prepare-unrelated", 0700))
	partial := []byte("interrupted publication")
	orphan := root + "/images/store/blobs/sha256/" + digest.FromBytes(partial).Encoded()
	check(t, os.WriteFile(orphan, partial, 0600))
	check(t, b.Recover(t.Context()))
	if _, err := os.Lstat(orphan); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("unreferenced interrupted blob remains")
	}
	store, err := image.Open(root)
	check(t, err)
	current, err := store.Pin(t.Context(), d.Reference())
	check(t, err)
	check(t, current.Close())
	if current.Manifest.Digest != p.Manifest.Digest {
		t.Fatal("recovery replaced committed image")
	}
	dirs, err = os.ReadDir(staging)
	check(t, err)
	if len(dirs) != 1 || dirs[0].Name() != "prepare-unrelated" {
		t.Fatal("wrong stage removed", dirs)
	}
}

func TestRefuseUnverifiedStage(t *testing.T) {
	for _, name := range []string{"unrelated", "replaced", "held", "live owner", "unknown", "unknown data", "replaced data", "replaced owner"} {
		t.Run(name, func(t *testing.T) {
			home := t.TempDir()
			q, err := acquire(t.Context(), home)
			check(t, err)
			s, err := q.createStage()
			check(t, err)
			dir := filepath.Dir(s.Disk.Path)
			var failure error
			switch name {
			case "live owner":
				check(t, q.lock.Close())
				failure = (Builder{Home: home}).Recover(t.Context())
			case "replaced":
				check(t, os.Rename(s.Disk.Path, q.root+"/displaced"))
				_, err := storage.CreateDisk(s.Disk.Path, s.Disk.Size, 4096)
				check(t, err)
			case "held":
				holder, err := storage.TryLock(s.Disk.Path)
				check(t, err)
				defer holder.Close()
			case "unknown":
				check(t, os.WriteFile(dir+"/unrecognized", []byte("preserve"), 0600))
			case "unknown data":
				check(t, os.WriteFile(s.data()+"/unrecognized", []byte("preserve"), 0600))
			case "replaced data":
				check(t, os.Rename(s.data(), q.root+"/displaced"))
				check(t, os.Mkdir(s.data(), 0700))
			case "replaced owner":
				data, err := os.ReadFile(dir + "/owner")
				check(t, err)
				check(t, os.Rename(dir+"/owner", q.root+"/displaced"))
				check(t, os.WriteFile(dir+"/owner", data, 0600))
			case "unrelated":
				check(t, os.Rename(dir, dir+"-other"))
				check(t, os.Mkdir(dir, 0700))
				_, err := storage.CreateDisk(s.Disk.Path, s.Disk.Size, 4096)
				check(t, err)
			}
			if name != "live owner" {
				failure = q.discard(t.Context(), s)
				check(t, q.lock.Close())
			}
			if failure == nil {
				t.Fatal("accepted unsafe cleanup")
			}
			if _, err := os.Lstat(s.Disk.Path); err != nil {
				t.Fatal("discarded unverified disk", err)
			}
		})
	}
}

func TestStageCreationFailure(t *testing.T) {
	// Darwin accepts the stage and data directories at this depth but rejects
	// the longer working-disk path. The next owner must not inherit a partial run.
	home, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	length := unix.PathMax - len("/.sbx/cache/staging/build-") - 32 - 8
	for len(home) < length {
		n := length - len(home) - 1
		if n > 240 {
			n = 190
		}
		home += "/" + strings.Repeat("a", n)
		check(t, os.Mkdir(home, 0700))
	}
	q := newTestQueue(t, home)
	if _, err := q.createStage(); !errors.Is(err, unix.ENAMETOOLONG) {
		t.Fatalf("expected disk path refusal: %v", err)
	}
	dirs, err := os.ReadDir(q.staging())
	check(t, err)
	if len(dirs) != 0 {
		t.Fatal("incomplete stage blocks following builds", dirs)
	}
}

func TestExclusiveFreshStage(t *testing.T) {
	home := t.TempDir()
	q := newTestQueue(t, home)
	if err := (Builder{Home: home}).Recover(t.Context()); !errors.Is(err, storage.ErrBusy) {
		t.Fatalf("recovery entered active queue: %v", err)
	}
	seen := map[storage.FileID]bool{}
	for range 2 {
		s, err := q.createStage()
		check(t, err)
		if !regexp.MustCompile(`^[a-f0-9]{32}$`).MatchString(s.RunID) || s.Disk.Path != filepath.Join(q.root, "cache/staging/build-"+s.RunID, "build.ext4") || s.Disk.ReadOnly || seen[s.Disk.ID] {
			t.Fatal("expected a fresh private working disk", s)
		}
		check(t, s.Disk.Check())
		seen[s.Disk.ID] = true
		check(t, q.state.Begin(t.Context(), s.RunID, "fixture"))
		check(t, q.discard(t.Context(), s))
		if _, err := os.Lstat(filepath.Dir(s.Disk.Path)); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("stage remains: %v", err)
		}
		if _, err := q.state.Result(s.RunID, "fixture"); !errors.Is(err, os.ErrNotExist) {
			t.Fatalf("retired journal remains: %v", err)
		}
	}
}
