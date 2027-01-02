package state_test

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

func start(t *testing.T, s *state.Store, w state.Workspace) *state.Owner {
	t.Helper()
	o, err := s.Start(t.Context(), w)
	check(t, err)
	t.Cleanup(func() { o.Close() })
	return o
}

func TestOneOwner(t *testing.T) {
	s, home := fixture(t)
	w := project(t, s, filepath.Join(home, "project"))
	other, err := state.Open(home)
	check(t, err)
	var ready sync.WaitGroup
	ready.Add(2)
	type result struct {
		owner *state.Owner
		err   error
	}
	results := make(chan result, 2)
	for _, contender := range []*state.Store{s, other} {
		go func() {
			ready.Done()
			ready.Wait()
			o, err := contender.Start(t.Context(), w)
			results <- result{o, err}
		}()
	}
	winner, loser := <-results, <-results
	if winner.err != nil {
		winner, loser = loser, winner
	}
	check(t, winner.err)
	defer winner.owner.Close()
	if !errors.Is(loser.err, storage.ErrBusy) {
		t.Fatalf("losing claim: %v", loser.err)
	}
	record := winner.owner.Record()
	if record.Workspace != w || record.RunID == "" || record.Host.PID != os.Getpid() || record.Host.Start <= 0 {
		t.Fatalf("incorrect owner: %+v", record)
	}
	peer := start(t, other, project(t, s, filepath.Join(home, "unrelated")))
	if peer.Record().RunID == record.RunID {
		t.Fatal("repeated Run ID")
	}
	reopened, err := state.Open(home)
	check(t, err)
	rows, err := reopened.Records(t.Context())
	check(t, err)
	if len(rows) != 2 || rows[0].RunID != record.RunID && rows[1].RunID != record.RunID {
		t.Fatalf("missing durable ownership: %+v", rows)
	}
	check(t, winner.owner.Close())
	if _, err = other.Start(t.Context(), w); !errors.Is(err, state.ErrRecovery) {
		t.Fatalf("superseded abandoned record: %v", err)
	}
}

func TestLockReplacedDuringAdmission(t *testing.T) {
	s, home := fixture(t)
	w := project(t, s, filepath.Join(home, "project"))
	locks := filepath.Join(home, ".sbx/state/locks")
	synctest.Test(t, func(t *testing.T) {
		guard, err := storage.TryLock(filepath.Join(locks, "admission.lock"))
		check(t, err)
		defer guard.Close()
		ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
		defer cancel()
		started := make(chan error, 1)
		go func() {
			o, err := s.Start(ctx, w)
			if o != nil {
				o.Close()
				t.Error("returned an owner under a replaced lifecycle lock")
			}
			started <- err
		}()

		// Probing before Start parks on admission can steal the lifecycle lock.
		synctest.Wait()
		select {
		case err := <-started:
			t.Fatalf("Start did not wait for admission: %v", err)
		default:
		}
		path := filepath.Join(locks, w.ID+".lock")
		probe, err := storage.TryLock(path)
		if probe != nil {
			probe.Close()
		}
		if !errors.Is(err, storage.ErrBusy) {
			t.Fatalf("Start did not hold the lifecycle lock: %v", err)
		}
		check(t, os.Rename(path, path+".old"))
		check(t, os.WriteFile(path, nil, 0600))
		check(t, guard.Close())
		if err := <-started; err == nil || errors.Is(err, storage.ErrBusy) {
			t.Errorf("expected rejection after lock replacement: %v", err)
		}
		check(t, ctx.Err())
	})
	rows, err := s.Records(t.Context())
	check(t, err)
	if len(rows) != 0 {
		t.Fatal("published an unowned record")
	}
}

func TestOwnershipIntegrity(t *testing.T) {
	for _, fault := range []string{"replaced project", "orphan", "corrupt record", "exposed record", "redirected state"} {
		t.Run(fault, func(t *testing.T) {
			s, home := fixture(t)
			w := project(t, s, filepath.Join(home, "project"))
			root := filepath.Join(home, ".sbx")
			if fault == "replaced project" {
				check(t, os.Rename(w.Path, w.Path+".old"))
				check(t, os.Mkdir(w.Path, 0700))
				if _, err := s.Start(t.Context(), w); err == nil {
					t.Fatal("accepted a stale approval")
				}
				return
			}
			owner := start(t, s, w)
			check(t, owner.Close())
			path := filepath.Join(root, "state/workspaces", w.ID+".json")
			switch fault {
			case "orphan":
				check(t, os.Remove(path))
			case "corrupt record":
				check(t, os.WriteFile(path, []byte(`{"RunID":"../wrong"}`), 0600))
			case "exposed record":
				check(t, os.Chmod(path, 0644))
			case "redirected state":
				path = filepath.Join(root, "state")
				check(t, os.Rename(path, path+".original"))
				check(t, os.Symlink(path+".original", path))
			}
			if _, err := s.Records(t.Context()); err == nil {
				t.Fatal("trusted incomplete ownership")
			}
			if _, err := s.Start(t.Context(), project(t, s, filepath.Join(home, "other"))); err == nil {
				t.Fatal("started despite unverified resources")
			}
		})
	}
}
