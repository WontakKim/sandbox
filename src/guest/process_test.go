package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"

	api "github.com/containerd/containerd/api/types/task"
)

func TestGateIdentity(t *testing.T) {
	p := &api.Process{ID: processID, Pid: 800, Terminal: true, Status: api.Status_RUNNING}
	gate := identityStamp{PID: 800, Start: "456", Namespace: "pid:[2]", Group: "/sbx/" + instance}
	init := identityStamp{PID: 300, Start: "123", Namespace: gate.Namespace, Group: gate.Group}
	if !matchesGate(p, processID, init, gate) {
		t.Fatal("rejected exact SDK gate")
	}
	for _, other := range []identityStamp{{PID: 802, Start: "456", Namespace: gate.Namespace, Group: gate.Group}, {PID: 800, Start: "456", Namespace: "pid:[3]", Group: gate.Group}, {PID: 800, Start: "456", Namespace: gate.Namespace, Group: "/other"}} {
		if matchesGate(p, processID, init, other) {
			t.Fatal("accepted unrelated task")
		}
	}
	if matchesGate(p, instance, init, gate) {
		t.Fatal("accepted wrong exec id")
	}
	start, err := startTime("800 (untrusted ) (name) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 908 300")
	if err != nil || start != "908" {
		t.Fatal(start, err)
	}
}

type execution struct {
	calls     []string
	stopped   bool
	failDrain bool
}

func (e *execution) stop(context.Context) error {
	e.calls = append(e.calls, "stop")
	e.stopped = true
	return nil
}
func (e *execution) exit(context.Context) (int, error) {
	e.calls = append(e.calls, "exit")
	if !e.stopped {
		return 0, errors.New("running")
	}
	return 37, nil
}
func (e *execution) reap(context.Context) error {
	e.calls = append(e.calls, "reap")
	if e.failDrain {
		return errors.New("still populated")
	}
	return nil
}

func TestReapZombieOutsideCgroupProcs(t *testing.T) {
	proc, journal := t.TempDir(), t.TempDir()+"/members"
	group := filepath.Join(t.TempDir(), "exec-"+processID)
	if err := os.Mkdir(group, 0700); err != nil {
		t.Fatal(err)
	}
	write := func(file, data string) {
		t.Helper()
		if err := os.WriteFile(file, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(group+"/cgroup.procs", "")
	write(group+"/cgroup.events", "populated 0\nfrozen 1\n")
	for pid, member := range map[string]string{"120": group, "121": group + "-other"} {
		if err := os.Mkdir(proc+"/"+pid, 0700); err != nil {
			t.Fatal(err)
		}
		write(proc+"/"+pid+"/cgroup", "0::"+member+"\n")
		write(proc+"/"+pid+"/stat", pid+" (child) Z 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 311")
	}
	if err := saveMembers(proc, group, journal); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := verifyReaped(ctx, proc, group, journal); !errors.Is(err, context.Canceled) {
		t.Fatal("missed already-zombie member", err)
	}
	if err := os.RemoveAll(proc + "/120"); err != nil {
		t.Fatal(err)
	}
	if err := verifyReaped(ctx, proc, group, journal); err != nil {
		t.Fatal("waited on another process group", err)
	}
}

func TestDrainAndReapAfterInterruptedKill(t *testing.T) {
	group, proc := t.TempDir(), t.TempDir()
	journal := t.TempDir() + "/members"
	if err := os.Mkdir(proc+"/120", 0700); err != nil {
		t.Fatal(err)
	}
	write := func(file, data string) {
		t.Helper()
		if err := os.WriteFile(file, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	stat := " 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 "
	write(proc+"/120/stat", "120 (child) S"+stat+"311")
	write(group+"/cgroup.procs", "120\n")
	write(group+"/cgroup.events", "populated 1\nfrozen 1\n")
	if err := saveMembers(proc, group, journal); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if err := verifyReaped(ctx, proc, group, journal); err == nil {
		t.Fatal("accepted populated cgroup")
	}
	write(proc+"/120/stat", "120 (child) Z"+stat+"311")
	write(group+"/cgroup.procs", "")
	write(group+"/cgroup.events", "populated 0\nfrozen 1\n")
	if err := saveMembers(proc, group, journal); err != nil {
		t.Fatal(err)
	}
	if err := verifyReaped(ctx, proc, group, journal); err == nil {
		t.Fatal("lost unreaped child on retry")
	}
	write(proc+"/120/stat", "120 (replacement) S"+stat+"921")
	write(proc+"/120/cgroup", "0::/unrelated\n")
	if err := verifyReaped(ctx, proc, group, journal); err != nil {
		t.Fatal("treated a reused pid as a survivor", err)
	}
}

func TestProcessReceipt(t *testing.T) {
	ctx := context.Background()
	path := filepath.Join(t.TempDir(), "exec")
	r := receipt{Container: instance, State: "running"}
	unit := &execution{failDrain: true}
	if err := r.clean(ctx, path, unit); err == nil {
		t.Fatal("reported partial cleanup as complete")
	}
	if err := readJSON(path, &r); err != nil || r.State == "clean" || r.Exit == nil || *r.Exit != 37 || !r.Closing {
		t.Fatal("lost exit or allowed reentry", err)
	}
	unit.failDrain = false
	if err := r.clean(ctx, path, unit); err != nil {
		t.Fatal(err)
	}
	if err := r.clean(ctx, path, unit); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(unit.calls, []string{"stop", "exit", "reap", "reap"}) || r.State != "clean" || *r.Exit != 37 {
		t.Fatal(r, unit.calls)
	}
	unit = &execution{stopped: true}
	r = receipt{Container: instance, State: "exited", Exit: new(0)}
	if err := r.clean(ctx, path, unit); err != nil || *r.Exit != 0 || !slices.Equal(unit.calls, []string{"stop", "reap"}) {
		t.Fatal("main exit must still drain descendants", err)
	}
	if _, err := os.Stat(path); err != nil {
		t.Fatal(err)
	}
}
