package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"

	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/core/containers"
	"github.com/containerd/containerd/v2/core/snapshots"
	"github.com/containerd/errdefs"
	"github.com/opencontainers/go-digest"
	"github.com/opencontainers/image-spec/identity"
)

const (
	snapshotter     = "overlayfs"
	pin             = "containerd.io/gc.root"
	generationLabel = "sbx.generation"
	identityLabel   = "sbx.identity"
)

var conflict = errors.New("cannot verify workspace snapshot or exclusive runtime ownership")

type slotRecord struct {
	Slot     string        `json:"slot"`
	Identity imageIdentity `json:"identity"`
	Parent   string        `json:"parent"`
}

func (s slotRecord) key() string { return "slot-" + s.Slot }

func (id imageIdentity) imageName() string {
	// Different host indexes can select the same platform manifest.
	return "sbx.local/image-" + strings.TrimPrefix(id.Index, "sha256:") + "@" + id.Manifest
}

func (id imageIdentity) chainID() (string, error) {
	if !validDigest(id.Index) || !validDigest(id.Manifest) || len(id.Layers) == 0 || len(id.Command) == 0 {
		return "", badImage
	}
	var layers []digest.Digest
	for _, layer := range id.Layers {
		if !validDigest(layer) {
			return "", badImage
		}
		layers = append(layers, digest.Digest(layer))
	}
	return identity.ChainID(layers).String(), nil
}

func committedParent(ctx context.Context, store snapshots.Snapshotter, id imageIdentity) (string, error) {
	chain, err := id.chainID()
	if err != nil {
		return "", err
	}
	parent, err := store.Stat(ctx, chain)
	if err != nil || parent.Name != chain || parent.Kind != snapshots.KindCommitted {
		return "", conflict
	}
	return chain, nil
}

func bindSlot(ctx context.Context, store snapshots.Snapshotter, key string, id imageIdentity, create bool) (slotRecord, error) {
	slot := slotRecord{Slot: key, Identity: id}
	if !token.MatchString(key) {
		return slot, badImage
	}
	parent, err := committedParent(ctx, store, id)
	if err != nil {
		return slot, err
	}
	slot.Parent = parent
	encoded, err := json.Marshal(id)
	if err != nil {
		return slot, err
	}
	active, err := store.Stat(ctx, slot.key())
	if create {
		if !errdefs.IsNotFound(err) {
			return slot, conflict
		}
		labels := map[string]string{pin: "true", identityLabel: string(encoded)}
		if _, err := store.Prepare(ctx, slot.key(), slot.Parent, snapshots.WithLabels(labels)); err != nil {
			return slot, err
		}
		active, err = store.Stat(ctx, slot.key())
	}
	if err != nil || active.Name != slot.key() || active.Kind != snapshots.KindActive || active.Parent != slot.Parent || active.Labels[pin] != "true" || active.Labels[identityLabel] != string(encoded) {
		return slot, conflict
	}
	return slot, nil
}

func listSlots(ctx context.Context, store snapshots.Snapshotter) (map[string]slotRecord, error) {
	var found []snapshots.Info
	err := store.Walk(ctx, func(_ context.Context, info snapshots.Info) error {
		if info.Kind == snapshots.KindActive || strings.HasPrefix(info.Name, "slot-") {
			found = append(found, info)
		}
		return nil
	})
	if err != nil {
		return nil, err
	}
	slots := map[string]slotRecord{}
	for _, info := range found {
		var id imageIdentity
		name, ok := strings.CutPrefix(info.Name, "slot-")
		if !ok || json.Unmarshal([]byte(info.Labels[identityLabel]), &id) != nil {
			return nil, conflict
		}
		slot, err := bindSlot(ctx, store, name, id, false)
		if err != nil {
			return nil, err
		}
		slots[info.Name] = slot
	}
	return slots, nil
}

type unit struct {
	Container string
	Slot      string
	Init      identityStamp
	UID, GID  int
	SSH       bool
	Mounts    []share
}

type rootPreparer interface {
	prepareRoot(context.Context, slotRecord, request) (unit, error)
	SnapshotService(string) snapshots.Snapshotter
}

func prepareSlotRoot(ctx context.Context, m rootPreparer, slot slotRecord, r request) (unit, error) {
	u, err := m.prepareRoot(ctx, slot, r)
	if err != nil {
		if cleanup := removeSlot(ctx, m.SnapshotService(snapshotter), slot.key()); cleanup != nil {
			return unit{}, cleanup
		}
	}
	return u, err
}

func deleteIdleEnvironment(ctx context.Context, c *client.Client, id, key string) error {
	obj, err := c.LoadContainer(ctx, id)
	if err != nil {
		return err
	}
	info, err := obj.Info(ctx)
	if err != nil || info.Snapshotter != snapshotter || info.SnapshotKey != key {
		return conflict
	}
	if _, err := obj.Task(ctx, nil); !errdefs.IsNotFound(err) {
		return conflict
	}
	if err := obj.Delete(ctx); err != nil {
		return err
	}
	return removeSlot(ctx, c.SnapshotService(snapshotter), key)
}

func removeSlot(ctx context.Context, store snapshots.Snapshotter, key string) error {
	if err := store.Remove(ctx, key); err != nil {
		return err
	}
	if _, err := store.Stat(ctx, key); !errdefs.IsNotFound(err) {
		return conflict
	}
	return nil
}

func checkBindings(slots map[string]slotRecord, objects []containers.Container, generation string) error {
	seen := map[string]bool{}
	for _, obj := range objects {
		slot, ok := slots[obj.SnapshotKey]
		if !ok || seen[obj.SnapshotKey] || !token.MatchString(obj.ID) || !token.MatchString(generation) || obj.Labels[generationLabel] != generation || obj.Image != slot.Identity.imageName() || obj.Snapshotter != snapshotter {
			return conflict
		}
		seen[obj.SnapshotKey] = true
	}
	return nil
}
