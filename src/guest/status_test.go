package main

import (
	"bytes"
	"context"
	"io"
	"os"
	"syscall"
	"testing"
	"testing/iotest"
	"time"

	tasks "github.com/containerd/containerd/api/services/tasks/v1"
	api "github.com/containerd/containerd/api/types/task"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
)

type taskService struct {
	tasks.TasksClient
	process *api.Process
}

func (s taskService) Get(_ context.Context, r *tasks.GetRequest, _ ...grpc.CallOption) (*tasks.GetResponse, error) {
	if r.ContainerID != instance || r.ExecID != processID {
		return nil, context.Canceled
	}
	return &tasks.GetResponse{Process: s.process}, nil
}

func TestCleanupFencesDelayedSubmission(t *testing.T) {
	ctx := t.Context()
	path := t.TempDir() + "/claimed"
	absent := &unavailableTask{code: codes.NotFound}
	if p, err := preparedProcess(ctx, absent, instance, processID, path); err != nil || p != nil {
		t.Fatal("unsubmitted intent was not cancellable", err)
	}
	if err := os.WriteFile(path, nil, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := preparedProcess(ctx, absent, instance, processID, path); err == nil {
		t.Fatal("treated delayed Exec as absent")
	}
	service := taskService{process: &api.Process{ID: processID, Status: api.Status_CREATED}}
	if _, err := preparedProcess(ctx, service, instance, processID, path); err == nil {
		t.Fatal("treated delayed Start as complete")
	}
	service.process.Status = api.Status_RUNNING
	service.process.Pid = 812
	if p, err := preparedProcess(ctx, service, instance, processID, path); err != nil || p.Pid != 812 {
		t.Fatal("late live gate cannot be cleaned", err)
	}
	if err := writeJSON(path, 812); err != nil {
		t.Fatal(err)
	}
	service.process.Status = api.Status_STOPPED
	if _, err := preparedProcess(ctx, service, instance, processID, path); err != nil {
		t.Fatal("lost known exit", err)
	}
	service.process.Pid = 813
	if _, err := preparedProcess(ctx, service, instance, processID, path); err == nil {
		t.Fatal("accepted the wrong completed submission")
	}
}

func TestTerminalHangup(t *testing.T) {
	input := terminalInput{reader: bytes.NewReader(nil), hangup: make(chan struct{})}
	if _, err := input.Read(make([]byte, 1)); err != io.EOF {
		t.Fatal(err)
	}
	select {
	case <-input.hangup:
		t.Fatal("ordinary EOF is not owner loss")
	default:
	}
	input.reader = iotest.ErrReader(syscall.EIO)
	if _, err := input.Read(make([]byte, 1)); err != syscall.EIO {
		t.Fatal(err)
	}
	select {
	case <-input.hangup:
	default:
		t.Fatal("ignored terminal hangup")
	}
}

func TestSDKReceiptWhileOutputOpen(t *testing.T) {
	path := t.TempDir() + "/receipt"
	r := receipt{Container: instance, State: "running", Stamp: identityStamp{PID: 800}}
	client := taskService{process: &api.Process{ID: processID, Pid: 801, Status: api.Status_STOPPED, ExitStatus: 23}}
	if err := r.observe(t.Context(), client, processID, path); err == nil || r.Exit != nil {
		t.Fatal("accepted replacement pid")
	}
	client.process.Pid = 800
	if err := r.observe(t.Context(), client, processID, path); err != nil {
		t.Fatal(err)
	}
	var saved receipt
	if err := readJSON(path, &saved); err != nil || saved.State != "exited" || saved.Exit == nil || *saved.Exit != 23 {
		t.Fatal("lost main status", err)
	}
	blocked := make(chan struct{})
	defer close(blocked)
	end := make(chan struct{})
	go func() { drainOutput(func() { <-blocked }); close(end) }()
	select {
	case <-end:
	case <-time.After(3 * time.Second):
		t.Fatal("output EOF blocked exit")
	}
}
