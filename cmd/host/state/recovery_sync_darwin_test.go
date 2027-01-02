package state

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"sbx/cmd/host/storage"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}

func interruptRemoval(t *testing.T, home, stage string) {
	ctx := t.Context()
	check(t, os.Mkdir(home, 0700))
	s, err := Open(home)
	check(t, err)
	project := filepath.Join(home, "project")
	check(t, os.Mkdir(project, 0700))
	check(t, os.WriteFile(filepath.Join(project, "keep"), []byte("untouched"), 0600))
	w, err := s.Resolve(project)
	check(t, err)
	o, err := s.Start(ctx, w)
	check(t, err)
	defer o.Close()
	disk, err := o.CreateDisk(ctx, 4096, 4096)
	check(t, err)
	before := o.Record()

	hasProof := false
	detached := func(r Record) error {
		if r.RunID != before.RunID || r.Host != before.Host || r.Disk != disk {
			t.Fatal("detachment requested for a different run or disk")
		}
		check(t, disk.Check())
		hasProof = true
		return nil
	}
	removed := disk.Path
	if stage == "rmdir" {
		removed = filepath.Dir(removed)
	}
	parent, err := os.Stat(filepath.Dir(removed))
	check(t, err)
	fault := errors.New("directory sync failed")
	syncParent := func(dir *os.File) error {
		info, err := dir.Stat()
		check(t, err)
		if err := dir.Sync(); err != nil {
			return err
		}
		// Removing other entries can sync this same parent before the disk is gone.
		if _, err := os.Lstat(removed); os.SameFile(parent, info) && errors.Is(err, os.ErrNotExist) {
			return fault
		}
		return nil
	}

	if err := o.finish(ctx, detached, syncParent); !hasProof || !errors.Is(err, fault) {
		t.Fatalf("expected sync failure after detachment: confirmed=%t err=%v", hasProof, err)
	}
	if _, err := s.Start(ctx, w); !errors.Is(err, storage.ErrBusy) {
		t.Fatalf("lost ownership after failed removal: %v", err)
	}
	rows, err := s.Records(ctx)
	check(t, err)
	if len(rows) != 1 || !rows[0].Removing || rows[0].RunID != before.RunID || rows[0].Disk != disk {
		t.Fatalf("lost removal record: %+v", rows)
	}
}

func TestRemovalSyncFailure(t *testing.T) {
	if stage := os.Getenv("SBX_TEST_REMOVAL_STAGE"); stage != "" {
		interruptRemoval(t, os.Getenv("HOME"), stage)
		return
	}
	bin, err := os.Executable()
	check(t, err)
	for _, stage := range []string{"unlink", "rmdir"} {
		t.Run(stage, func(t *testing.T) {
			ctx := t.Context()
			home := filepath.Join(t.TempDir(), "home")
			cmd := exec.CommandContext(ctx, bin, "-test.run=^TestRemovalSyncFailure$")
			cmd.Env = []string{"HOME=" + home, "SBX_TEST_REMOVAL_STAGE=" + stage}
			if output, err := cmd.CombinedOutput(); err != nil {
				t.Fatalf("interrupted owner: %v\n%s", err, output)
			}

			s, err := Open(home)
			check(t, err)
			rows, err := s.Records(ctx)
			check(t, err)
			if len(rows) != 1 || !rows[0].Removing || rows[0].Host.PID != cmd.Process.Pid {
				t.Fatalf("missing interrupted run: %+v", rows)
			}
			r := rows[0]
			if _, err := os.Lstat(r.Disk.Path); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("disk still present after unlink: %v", err)
			}
			dir := filepath.Dir(r.Disk.Path)
			info, err := os.Lstat(dir)
			if stage == "unlink" {
				check(t, err)
				if storage.Identity(info) != r.Runtime {
					t.Fatal("runtime directory changed after unlink")
				}
			} else if !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("runtime directory still present after rmdir: %v", err)
			}
			if _, err := s.Start(ctx, r.Workspace); !errors.Is(err, ErrRecovery) {
				t.Fatalf("unresolved removal did not block admission: %v", err)
			}

			stale := r
			stale.Disk.ID.Inode++
			detached := func(seen Record) error {
				if seen.RunID != r.RunID || seen.Disk != r.Disk {
					t.Fatal("recovery requested proof for a different run or disk")
				}
				return nil
			}
			if err := s.Recover(ctx, stale, detached); !errors.Is(err, ErrRecovery) {
				t.Fatalf("accepted mismatched disk identity: %v", err)
			}
			check(t, s.Recover(ctx, r, detached))
			if _, err := os.Lstat(dir); !errors.Is(err, os.ErrNotExist) {
				t.Fatalf("runtime directory survived recovery: %v", err)
			}

			next, err := s.Start(ctx, r.Workspace)
			check(t, err)
			defer next.Close()
			if next.Record().RunID == r.RunID || s.Recover(ctx, r, detached) == nil {
				t.Fatal("stale removal could target the next run")
			}
			check(t, next.Finish(ctx, nil))
			data, err := os.ReadFile(filepath.Join(home, "project", "keep"))
			check(t, err)
			if string(data) != "untouched" {
				t.Fatalf("changed project data: %q", data)
			}
		})
	}
}
