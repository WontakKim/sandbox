package state_test

import (
	"errors"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"sbx/cmd/host/state"
)

func TestPrivateListenerBoundary(t *testing.T) {
	_, home := fixture(t)
	home = filepath.Join(home, strings.Repeat("s", 120))
	check(t, os.Mkdir(home, 0700))
	s, err := state.Open(home)
	check(t, err)
	ctx := t.Context()
	o := start(t, s, project(t, s, filepath.Join(home, "project")))
	dir := filepath.Join("/private/tmp", "sbx-"+o.Record().RunID)
	defer os.Remove(dir)
	failure := errors.New("bind refused")
	if _, err := o.Listen(ctx, func(string) (net.Listener, error) { return nil, failure }); !errors.Is(err, failure) {
		t.Fatal(err)
	}
	if _, err := os.Stat(dir); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("failed listener left an unregistered socket directory")
	}
}

func TestShortSocketCannotBecomeAShare(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	o := start(t, s, project(t, s, filepath.Join(home, "project")))
	listener, err := o.Listen(ctx, testListen)
	check(t, err)
	defer listener.Close()
	dir := filepath.Dir(o.Record().Socket)
	defer os.Remove(dir)
	peer := start(t, s, project(t, s, filepath.Join(home, "other")))
	if err := peer.AddMounts(ctx, state.Mount{Path: dir}); !errors.Is(err, state.ErrOverlap) {
		t.Error("socket exposed to guest", err)
	}
	if w, err := s.Resolve(dir); err == nil {
		if other, err := s.Start(ctx, w); err == nil {
			other.Close()
			t.Error("socket directory admitted as a project")
		}
	}
	check(t, listener.Close())
	check(t, o.Finish(ctx, nil))
}

func TestOperationDirectoryReplacement(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	const run = "0123456789abcdef0123456789abcdef"
	check(t, s.Begin(ctx, run, "pending"))
	operations := filepath.Join(home, ".sbx/state/operations")
	check(t, os.Rename(operations, operations+".saved"))
	check(t, os.Mkdir(operations, 0700))
	if err := s.Begin(ctx, run, "pending"); err == nil {
		t.Fatal("replay admitted after replacing the operations directory")
	}
}

func TestDamagedDiskStopsAdmission(t *testing.T) {
	s, home := fixture(t)
	ctx := t.Context()
	o := start(t, s, project(t, s, filepath.Join(home, "project")))
	disk, err := o.CreateDisk(ctx, 1<<30, 1<<20)
	check(t, err)
	check(t, os.Truncate(disk.Path, 0))
	if err := o.AddMounts(ctx); err == nil {
		t.Error("admitted launch with damaged disk")
	}
	if _, err := s.Records(ctx); !errors.Is(err, state.ErrRecovery) {
		t.Error("damaged disk not reported", err)
	}
}
