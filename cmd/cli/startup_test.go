package main

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto"
	"sbx/proto/host"
)

// The sibling reports the test server's independently observable PID, just
// as a new Host would when directing the CLI to a running workspace.
func peer(t *testing.T, handler host.HostServer, workspace string) string {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "sbx-cli-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := os.RemoveAll(dir); err != nil {
			t.Error(err)
		}
	})
	socket := filepath.Join(dir, "peer.sock")
	listener, err := host.Listen(socket)
	if err != nil {
		t.Fatal(err)
	}
	server, err := host.NewServer(workspace, "active", handler)
	if err != nil {
		t.Fatal(err)
	}
	go server.Serve(listener)
	t.Cleanup(server.Stop)
	data, err := json.Marshal(map[string]any{"socket": socket, "identity": &host.Identity{Version: rpc.Version, WorkspaceId: workspace, RunId: "active", Pid: int64(os.Getpid())}})
	if err != nil {
		t.Fatal(err)
	}
	return string(data) + "\n"
}

func sibling(t *testing.T, cmd *exec.Cmd, ready string) {
	t.Helper()
	script := `#!/bin/sh
set -eu
[ "$PWD" = / ] && [ -z "${DO_NOT_SHARE+x}" ] && [ "$PATH" = /usr/bin:/bin:/usr/sbin:/sbin ] || exit 1
if [ "$#" -ne 0 ]; then
  [ "$#" -eq 2 ] && [ "$1" = --workspace ] && [ "$2" = "$HOME" ] || exit 1
fi
printf '%s\n' "$@" >> "$HOME/args"
/bin/cat "$HOME/ready" >&3
`
	if err := os.WriteFile(filepath.Join(cmd.Dir, "sbx-host"), []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cmd.Dir, "ready"), []byte(ready), 0600); err != nil {
		t.Fatal(err)
	}
}

type inspector struct {
	host.UnimplementedHostServer
	calls atomic.Int32
}

func (h *inspector) Inspect(_ context.Context, query *host.InspectRequest) (*host.InspectReply, error) {
	h.calls.Add(1)
	if query.View != host.InspectRequest_WORKSPACES || query.Id != "012345abcdef" {
		return nil, status.Error(codes.InvalidArgument, "wrong view or ID")
	}
	return &host.InspectReply{Workspaces: []*host.Workspace{{Id: "012345abcdef", Status: "running"}}}, nil
}

func TestPrivateConnection(t *testing.T) {
	h := new(inspector)
	cmd := cli(t, "ls", "012345abcdef", "-q")
	sibling(t, cmd, peer(t, h, ""))
	out, diag := checkCLI(t, cmd, 0)
	if out != "012345abcdef\n" || diag != "" || h.calls.Load() != 1 {
		t.Fatalf("%q %q calls=%d", out, diag, h.calls.Load())
	}
}

func TestStartupFailure(t *testing.T) {
	h := new(inspector)
	for _, scenario := range []string{"missing", "wrong role", "wrong run", "no newline", "oversize", "failure", "relative home"} {
		t.Run(scenario, func(t *testing.T) {
			cmd := cli(t, "ls", "012345abcdef", "-q")
			role := ""
			if scenario == "wrong role" {
				role = "project"
			}
			ready := peer(t, h, role)
			switch scenario {
			case "wrong run":
				ready = strings.ReplaceAll(ready, "active", "expired")
			case "no newline":
				ready = strings.TrimSpace(ready)
			case "oversize":
				ready = strings.Repeat(" ", 16384) + ready
			case "failure":
				ready = `{"error":"ownership check failed"}` + "\n"
			case "relative home":
				cmd.Env = append(cmd.Env, "HOME=.")
			}
			if scenario != "missing" {
				sibling(t, cmd, ready)
			}
			out, diag := checkCLI(t, cmd, 1)
			if out != "" || diag == "" || h.calls.Load() != 0 || scenario == "failure" && !strings.Contains(diag, "ownership check failed") || scenario == "relative home" && !strings.Contains(diag, "HOME") {
				t.Fatalf("%q %q calls=%d", out, diag, h.calls.Load())
			}
		})
	}
}
