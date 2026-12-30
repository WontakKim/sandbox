package main

import (
	"context"
	"testing"

	"github.com/containerd/containerd/v2/core/containers"
	"github.com/containerd/containerd/v2/core/mount"
	"github.com/containerd/containerd/v2/core/snapshots"
	"github.com/containerd/errdefs"
	"github.com/opencontainers/go-digest"
)

type fakeSnapshots struct {
	snapshots.Snapshotter
	data map[string]snapshots.Info
}

func (s fakeSnapshots) Stat(_ context.Context, key string) (snapshots.Info, error) {
	if info, ok := s.data[key]; ok {
		return info, nil
	}
	return snapshots.Info{}, errdefs.ErrNotFound
}
func (s fakeSnapshots) Prepare(_ context.Context, key, parent string, opts ...snapshots.Opt) ([]mount.Mount, error) {
	info := snapshots.Info{Name: key, Kind: snapshots.KindActive, Parent: parent}
	for _, opt := range opts {
		if err := opt(&info); err != nil {
			return nil, err
		}
	}
	s.data[key] = info
	return nil, nil
}
func TestPinnedSlot(t *testing.T) {
	ctx := context.Background()
	parent := digest.FromString("committed").String()
	id := imageIdentity{digest.FromString("index").String(), digest.FromString("manifest").String(), []string{parent}, []string{"bash"}}
	store := fakeSnapshots{data: map[string]snapshots.Info{parent: {Name: parent, Kind: snapshots.KindCommitted}}}
	if _, err := bindSlot(ctx, store, instance, id, false); err == nil || len(store.data) != 1 {
		t.Fatal("recreated missing slot")
	}
	slot, err := bindSlot(ctx, store, instance, id, true)
	if err != nil || slot.Parent != parent {
		t.Fatal(slot, err)
	}
	if _, err := bindSlot(ctx, store, instance, id, true); err == nil {
		t.Fatal("replaced existing slot")
	}
	if _, err := bindSlot(ctx, store, instance, id, false); err != nil {
		t.Fatal(err)
	}
	key := slot.key()
	info := store.data[key]
	if info.Kind != snapshots.KindActive || info.Parent != parent || info.Labels["containerd.io/gc.root"] != "true" {
		t.Fatal("unprotected active snapshot")
	}
	other := id
	other.Index = digest.FromString("other").String()
	if _, err := bindSlot(ctx, store, instance, other, false); err == nil {
		t.Fatal("crossed generations")
	}
	delete(info.Labels, "containerd.io/gc.root")
	if _, err := bindSlot(ctx, store, instance, id, false); err == nil {
		t.Fatal("accepted lost pin")
	}
}

func TestContainerAccounting(t *testing.T) {
	slot := slotRecord{Slot: instance, Identity: imageIdentity{Manifest: digest.FromString("base").String()}}
	binding := containers.Container{ID: processID, Image: slot.Identity.imageName(), SnapshotKey: slot.key(), Snapshotter: "overlayfs", Labels: map[string]string{"sbx.generation": generation}}
	known := map[string]slotRecord{slot.key(): slot}
	stale := binding
	stale.Labels = map[string]string{generationLabel: instance}
	if err := checkBindings(known, []containers.Container{stale}, generation); err == nil {
		t.Fatal("accepted another boot's environment")
	}
	if err := checkBindings(known, []containers.Container{binding}, generation); err != nil {
		t.Fatal(err)
	}
	other := binding
	other.ID = instance
	if err := checkBindings(known, []containers.Container{binding, other}, generation); err == nil {
		t.Fatal("two writers")
	}
	other.SnapshotKey = "foreign"
	if err := checkBindings(known, []containers.Container{other}, generation); err == nil {
		t.Fatal("unknown writer")
	}
}
