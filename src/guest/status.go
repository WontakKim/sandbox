package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"os"
	"syscall"
	"time"

	tasks "github.com/containerd/containerd/api/services/tasks/v1"
	api "github.com/containerd/containerd/api/types/task"
	"github.com/containerd/errdefs"
	"github.com/containerd/errdefs/pkg/errgrpc"
)

func getProcess(ctx context.Context, client tasks.TasksClient, container, process string) (*api.Process, error) {
	result, err := client.Get(ctx, &tasks.GetRequest{ContainerID: container, ExecID: process})
	if err != nil {
		return nil, errgrpc.ToNative(err)
	}
	p := result.Process
	if p == nil || p.ID != process {
		return nil, conflict
	}
	return p, nil
}

// With the start lock held, no claim means no submission. An empty claim
// can outlive a timed-out RPC: only an observed start proves it has settled.
func preparedProcess(ctx context.Context, client tasks.TasksClient, container, id, claim string) (*api.Process, error) {
	data, readErr := os.ReadFile(claim)
	p, err := getProcess(ctx, client, container, id)
	if errors.Is(readErr, os.ErrNotExist) && errdefs.IsNotFound(err) {
		return nil, nil
	}
	if readErr != nil || err != nil || p.Pid <= 1 || (p.Status != api.Status_RUNNING && p.Status != api.Status_STOPPED) {
		return nil, conflict
	}
	var pid uint32
	if len(data) > 0 && (json.Unmarshal(data, &pid) != nil || pid != p.Pid) {
		return nil, conflict
	}
	return p, nil
}

// Query the shim directly. A descendant can keep the terminal open after the
// foreground command exits, and an attach client can disappear at any time.
func (r *receipt) observe(ctx context.Context, client tasks.TasksClient, process, path string) error {
	if r.State != "running" {
		return nil
	}
	p, err := getProcess(ctx, client, r.Container, process)
	if err != nil {
		return err
	}
	if int(p.Pid) != r.Stamp.PID {
		return conflict
	}
	switch p.Status {
	case api.Status_RUNNING:
		return nil
	case api.Status_STOPPED:
		r.State = "exited"
		r.Exit = new(int(p.ExitStatus))
		return writeJSON(path, r)
	default:
		return conflict
	}
}

type terminalInput struct {
	reader io.Reader
	hangup chan struct{}
}

func (input terminalInput) Read(p []byte) (int, error) {
	n, err := input.reader.Read(p)
	if errors.Is(err, syscall.EIO) {
		close(input.hangup)
	}
	return n, err
}

func drainOutput(wait func()) {
	done := make(chan struct{})
	go func() { wait(); close(done) }()
	select {
	case <-done:
	case <-time.After(500 * time.Millisecond):
	}
}
