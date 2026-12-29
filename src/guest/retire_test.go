package main

import (
	"context"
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

func TestMetadataOnlyRecovery(t *testing.T) {
	ctx := t.Context()
	m := &metadata{}
	task := &unavailableTask{code: codes.Unavailable}
	key := "slot-" + instance
	s := fakeSnapshots{data: map[string]snapshots.Info{key: {Kind: snapshots.KindActive}}}
	c, err := client.New("", client.WithServices(client.WithContainerStore(m), client.WithTaskClient(task), client.WithSnapshotters(map[string]snapshots.Snapshotter{"overlayfs": s})))
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	if err := deleteIdleMetadata(ctx, c, processID, key); err == nil || m.removed != "" {
		t.Fatal("uncertain task treated as absent")
	}
	task.code = codes.NotFound
	if err := deleteIdleMetadata(ctx, c, processID, "foreign"); err == nil || m.removed != "" {
		t.Fatal("deleted a different binding")
	}
	if err := deleteIdleMetadata(ctx, c, processID, key); err != nil || m.removed != processID || s.data[key].Kind != snapshots.KindActive {
		t.Fatal("must retire metadata only", err)
	}
}
