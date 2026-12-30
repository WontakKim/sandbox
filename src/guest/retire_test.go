package main

import (
	"context"
	"errors"
	"testing"

	tasks "github.com/containerd/containerd/api/services/tasks/v1"
	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/containers"
	"github.com/containerd/containerd/v2/core/snapshots"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

type metadata struct {
	containers.Store
	removed string
}

func (m *metadata) Get(_ context.Context, id string) (containers.Container, error) {
	return containers.Container{ID: id, Snapshotter: "overlayfs", SnapshotKey: "slot-" + instance}, nil
}
func (m *metadata) Delete(_ context.Context, id string) error      { m.removed = id; return nil }
func (s fakeSnapshots) Remove(_ context.Context, key string) error { delete(s.data, key); return nil }

type unavailableTask struct {
	tasks.TasksClient
	code codes.Code
}

func (s *unavailableTask) Get(_ context.Context, _ *tasks.GetRequest, _ ...grpc.CallOption) (*tasks.GetResponse, error) {
	return nil, status.Error(s.code, "fixture")
}

func TestRetireIdleEnvironment(t *testing.T) {
	ctx := t.Context()
	m := &metadata{}
	task := &unavailableTask{code: codes.Unavailable}
	key := "slot-" + instance
	s := fakeSnapshots{data: map[string]snapshots.Info{key: {Kind: snapshots.KindActive}, "peer": {Kind: snapshots.KindActive}}}
	c, err := client.New("", client.WithServices(client.WithContainerStore(m), client.WithTaskClient(task), client.WithSnapshotters(map[string]snapshots.Snapshotter{"overlayfs": s})))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if err := deleteIdleEnvironment(ctx, c, processID, key); err == nil || m.removed != "" || len(s.data) != 2 {
		t.Fatal("uncertain task treated as absent")
	}
	task.code = codes.NotFound
	if err := deleteIdleEnvironment(ctx, c, processID, "foreign"); err == nil || m.removed != "" || len(s.data) != 2 {
		t.Fatal("deleted a different binding")
	}
	if err := deleteIdleEnvironment(ctx, c, processID, key); err != nil || m.removed != processID || len(s.data) != 1 || s.data["peer"].Kind != snapshots.KindActive {
		t.Fatal("must retire only the idle environment and its snapshot", err)
	}
}

type retainedSnapshots struct{ fakeSnapshots }

func (s retainedSnapshots) Remove(context.Context, string) error { return nil }

type rootFixture struct {
	store snapshots.Snapshotter
	err   error
}

func (f rootFixture) SnapshotService(string) snapshots.Snapshotter { return f.store }
func (f rootFixture) prepareRoot(_ context.Context, slot slotRecord, _ request) (unit, error) {
	return unit{Slot: slot.Slot}, f.err
}

func TestPreparedRootKeepsItsSlot(t *testing.T) {
	slot := slotRecord{Slot: instance}
	store := fakeSnapshots{data: map[string]snapshots.Info{slot.key(): {Kind: snapshots.KindActive}}}
	u, err := prepareSlotRoot(t.Context(), rootFixture{store: store}, slot, request{Slot: instance, Create: true})
	if err != nil || u.Slot != instance || store.data[slot.key()].Kind != snapshots.KindActive {
		t.Fatal("expected the prepared root and its writable snapshot", u, err)
	}
}

func TestRejectedRootDiscardsOnlyItsNewSlot(t *testing.T) {
	slot := slotRecord{Slot: instance}
	r := request{Slot: instance, Create: true}
	key, peer := "slot-"+instance, "slot-"+processID
	store := fakeSnapshots{data: map[string]snapshots.Info{
		key:  {Kind: snapshots.KindActive},
		peer: {Kind: snapshots.KindActive},
	}}
	rejected := errors.New("root preparation failed")
	m := rootFixture{store: retainedSnapshots{store}, err: rejected}
	if _, err := prepareSlotRoot(t.Context(), m, slot, r); !errors.Is(err, conflict) {
		t.Errorf("retained writable snapshot: got %v, want conflict", err)
	}
	m.store = store
	if _, err := prepareSlotRoot(t.Context(), m, slot, r); !errors.Is(err, rejected) {
		t.Errorf("confirmed cleanup: got %v, want %v", err, rejected)
	}
	if len(store.data) != 1 || store.data[peer].Kind != snapshots.KindActive {
		t.Fatal("expected only the active peer snapshot", store.data)
	}
}
