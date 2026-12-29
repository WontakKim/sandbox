package main

import (
	"context"
	"os"
	"path/filepath"
	"slices"
	"testing"

	"github.com/containerd/containerd/v2/pkg/namespaces"
	specs "github.com/opencontainers/runtime-spec/specs-go"
)

func TestCleanupCancelsPendingRelease(t *testing.T) {
	dir := t.TempDir()
	path, pending := dir+"/receipt", dir+"/pending"
	if err := writeJSON(path, receipt{Generation: generation, Container: instance, State: "prepared"}); err != nil {
		t.Fatal(err)
	}
	if err := writeJSON(pending, command{UID: 1010, GID: 1011}); err != nil {
		t.Fatal(err)
	}
	if err := cancelPending(path, pending, generation, processID); err == nil {
		t.Fatal("different task cancelled admission")
	}
	if _, err := os.Stat(pending); err != nil {
		t.Fatal(err)
	}
	if err := cancelPending(path, pending, generation, instance); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(pending, dir+"/permit"); !os.IsNotExist(err) {
		t.Fatal("late release remained possible")
	}
}

func TestGatedProcess(t *testing.T) {
	ctx := namespaces.WithNamespace(context.Background(), "sbx")
	grants := []share{{"/mnt/readonly", "file", false}, {"/mnt/data", "directory", true}}
	spec, err := taskSpec(ctx, instance, grants, true)
	if err != nil {
		t.Fatal(err)
	}
	for _, ns := range spec.Linux.Namespaces {
		if ns.Type == specs.NetworkNamespace {
			t.Fatal("isolated network")
		}
	}
	if spec.Linux.CgroupsPath != "/sbx/"+instance || !spec.Process.NoNewPrivileges || len(spec.Process.Capabilities.Effective) != 0 {
		t.Fatal("privileged or untracked init")
	}
	want := map[string]bool{workspace: false, settings: true, tools: true, "/etc/hosts": true, "/etc/resolv.conf": true, agentSocket: true, "/mnt/readonly": true, "/mnt/data": false}
	for _, m := range spec.Mounts {
		ro, ok := want[m.Destination]
		if !ok {
			continue
		}
		if m.Type != "bind" || slices.Contains(m.Options, "ro") != ro || !slices.Contains(m.Options, "nosuid") || !slices.Contains(m.Options, "nodev") {
			t.Fatal(m)
		}
		delete(want, m.Destination)
	}
	if len(want) > 0 {
		t.Fatal(want)
	}
	gate := gateSpec(processID)
	if !gate.NoNewPrivileges || !gate.Terminal || gate.Cwd != "/" || len(gate.Env) != 0 || !slices.Equal(gate.Capabilities.Effective, []string{"CAP_SETUID", "CAP_SETGID"}) {
		t.Fatal("unsafe gate")
	}
	cmd, err := buildCommand(1081, 1082, []string{"PATH=/bin", "HOME=/home/sandbox", "VALUE=old", "SSH_AUTH_SOCK=/tmp/unsafe"}, []string{"bash", "a b"}, map[string]string{"VALUE": "secret"}, true)
	if err != nil || cmd.UID != 1081 || cmd.GID != 1082 || !slices.Contains(cmd.Env, "VALUE=secret") || slices.Contains(cmd.Env, "VALUE=old") || !slices.Contains(cmd.Env, "SSH_AUTH_SOCK="+agentSocket) || slices.Contains(cmd.Env, "SSH_AUTH_SOCK=/tmp/unsafe") {
		t.Fatal("unsafe user launch", err)
	}
	dir := t.TempDir()
	pending := filepath.Join(dir, "pending")
	permit := filepath.Join(dir, "permit")
	if err := writeJSON(pending, cmd); err != nil {
		t.Fatal(err)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err := waitForPermit(cancelled, permit); err == nil {
		t.Fatal("released without approval")
	}
	if err := os.Rename(pending, permit); err != nil {
		t.Fatal(err)
	}
	approved, err := waitForPermit(ctx, permit)
	if err != nil || approved.UID != cmd.UID || !slices.Equal(approved.Args, cmd.Args) {
		t.Fatal("wrong permit", err)
	}
}
