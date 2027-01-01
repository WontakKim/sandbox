package state_test

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

func TestRecoverAfterHostExit(t *testing.T) {
	if home := os.Getenv("SBX_TEST_OWNER_HOME"); home != "" {
		s, err := state.Open(home)
		check(t, err)
		owner := start(t, s, project(t, s, filepath.Join(home, "project")))
		_, err = owner.CreateDisk(t.Context(), 4<<30, 1<<20)
		check(t, err)
		// The OS, not a graceful cleanup, releases this process's lock.
		os.Exit(23)
	}
	s, home := fixture(t)
	bin, err := os.Executable()
	check(t, err)
	ctx := t.Context()
	cmd := exec.CommandContext(ctx, bin, "-test.run=^TestRecoverAfterHostExit$")
	cmd.Env = []string{"SBX_TEST_OWNER_HOME=" + home, "HOME=" + home}
	output, err := cmd.CombinedOutput()
	var exited *exec.ExitError
	if !errors.As(err, &exited) || exited.ExitCode() != 23 {
		t.Fatalf("child did not leave a reservation: %v %s", err, output)
	}
	rows, err := s.Records(ctx)
	check(t, err)
	if len(rows) != 1 {
		t.Fatal(rows)
	}
	r := rows[0]
	if err := s.Recover(ctx, r, nil); err == nil {
		t.Fatal("deleted without proof")
	}
	attached := errors.New("disk still attached")
	if err := s.Recover(ctx, r, func(state.Record) error { return attached }); !errors.Is(err, attached) {
		t.Fatal("failed detachment was not reported", err)
	}
	check(t, r.Disk.Check())
	confirmed := false
	check(t, s.Recover(ctx, r, func(seen state.Record) error {
		confirmed = seen.Disk == r.Disk && seen.Host.PID == cmd.Process.Pid && seen.RunID == r.RunID
		return nil
	}))
	if _, err := os.Stat(r.Disk.Path); !confirmed || !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("did not reclaim confirmed disk: %v", err)
	}
	next := start(t, s, r.Workspace)
	if next.Record().RunID == r.RunID {
		t.Fatal("reused previous run identity")
	}
	if err := s.Recover(ctx, r, nil); err == nil {
		t.Fatal("stale target recovered a new run")
	}
	check(t, next.Finish(ctx, nil))
}

func TestCannotRecoverLiveProcess(t *testing.T) {
	s, home := fixture(t)
	o := start(t, s, project(t, s, filepath.Join(home, "project")))
	disk, err := o.CreateDisk(t.Context(), 1<<30, 1<<20)
	check(t, err)
	r := o.Record()
	for _, release := range []bool{false, true} {
		if release {
			check(t, o.Close())
		}
		if err := s.Recover(t.Context(), r, func(state.Record) error {
			t.Fatal("requested VM proof for a live process")
			return nil
		}); err == nil {
			t.Fatal("recovered a live process")
		}
		check(t, disk.Check())
	}
}

func TestCleanupRechecksAfterProof(t *testing.T) {
	for _, fault := range []string{"disk", "lock", "record", "directory", "unknown", "private state"} {
		t.Run(fault, func(t *testing.T) {
			s, home := fixture(t)
			w := project(t, s, filepath.Join(home, "project"))
			o := start(t, s, w)
			disk, err := o.CreateDisk(t.Context(), 1<<30, 1<<20)
			check(t, err)
			stateDir := filepath.Join(home, ".sbx/state")
			called := false
			err = o.Finish(t.Context(), func(state.Record) error {
				called = true
				switch fault {
				case "disk":
					check(t, os.Rename(disk.Path, disk.Path+".old"))
					_, err := storage.CreateDisk(disk.Path, disk.Size, 1<<20)
					check(t, err)
				case "lock":
					path := filepath.Join(stateDir, "locks", w.ID+".lock")
					check(t, os.Rename(path, path+".old"))
					check(t, os.WriteFile(path, nil, 0600))
				case "record":
					path := filepath.Join(stateDir, "workspaces", w.ID+".json")
					check(t, os.WriteFile(path, []byte("{}"), 0600))
				case "directory":
					dir := filepath.Dir(disk.Path)
					check(t, os.Rename(dir, dir+".old"))
					check(t, os.Mkdir(dir, 0700))
					for _, name := range []string{"disk.ext4", "images"} {
						check(t, os.Rename(filepath.Join(dir+".old", name), filepath.Join(dir, name)))
					}
				case "unknown":
					check(t, os.WriteFile(disk.Path+".unknown", nil, 0600))
				case "private state":
					path := filepath.Join(stateDir, "workspaces")
					check(t, os.Rename(path, path+".old"))
					check(t, os.Mkdir(path, 0700))
					check(t, os.Rename(filepath.Join(path+".old", w.ID+".json"), filepath.Join(path, w.ID+".json")))
				}
				return nil
			})
			if !called || err == nil {
				t.Fatal("cleanup not fenced across proof", err)
			}
			if _, err := os.Stat(disk.Path); err != nil {
				t.Fatal("removed uncertain disk", err)
			}
		})
	}
}

func TestFinishRemovesOnlyOwnedResources(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	w := project(t, s, filepath.Join(home, "project"))
	o := start(t, s, w)
	peer := start(t, s, project(t, s, filepath.Join(home, "other")))
	listener, err := o.Listen(ctx, testListen)
	check(t, err)
	disk, err := o.CreateDisk(ctx, 1<<30, 1<<20)
	check(t, err)
	source := filepath.Join(home, ".sbx/cache/prepared/rootfs.ext4")
	check(t, os.WriteFile(source, make([]byte, 4096), 0400))
	sealed, err := storage.InspectDisk(source)
	check(t, err)
	_, err = o.CloneImage(ctx, sealed, fmt.Sprintf("%064x", 1))
	check(t, err)
	check(t, listener.Close())
	if err := o.Finish(ctx, nil); err == nil {
		t.Fatal("released attached disk")
	}
	check(t, o.Finish(ctx, func(state.Record) error { return nil }))
	for _, path := range []string{filepath.Dir(disk.Path), o.Record().Socket} {
		if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
			t.Fatal("leaked", path, err)
		}
	}
	check(t, sealed.Check())
	if _, err := os.Stat(w.Path); err != nil {
		t.Fatal("project lost", err)
	}
	rows, err := s.Records(ctx)
	check(t, err)
	if len(rows) != 1 || rows[0].RunID != peer.Record().RunID {
		t.Fatal("lost peer", rows)
	}
	next := start(t, s, w)
	check(t, next.Finish(ctx, nil))
}
