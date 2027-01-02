package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"sbx/proto/host"
)

func TestHostEntrypoint(t *testing.T) {
	root, err := filepath.EvalSymlinks(t.TempDir())
	check := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	check(err)
	check(os.Mkdir(root+"/home", 0700))
	check(os.Mkdir(root+"/project", 0700))
	check(os.Symlink(root+"/home", root+"/alias"))
	check(os.Mkdir(root+"/bin", 0700))
	build := exec.CommandContext(t.Context(), "go", "build", "-mod=readonly", "-o", root+"/bin/sbx-host", ".")
	if data, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build Host: %v %s", err, data)
	}
	check(os.Symlink(root+"/bin/sbx-host", root+"/entry"))
	for _, args := range [][]string{nil, {"--workspace", root + "/project"}, {"--workspace", ""}, {"--workspace", "relative"}, {"--other"}} {
		ctx, cancel := context.WithTimeout(t.Context(), 8*time.Second)
		defer cancel()
		r, w, err := os.Pipe()
		check(err)
		cmd := exec.CommandContext(ctx, root+"/entry", args...)
		cmd.Env = []string{"HOME=" + root + "/alias", "PATH=/usr/bin:/bin:/usr/sbin:/sbin"}
		cmd.Dir = "/"
		cmd.ExtraFiles = []*os.File{w}
		var logs bytes.Buffer
		cmd.Stdout = &logs
		cmd.Stderr = &logs
		check(cmd.Start())
		check(w.Close())
		data, err := io.ReadAll(io.LimitReader(r, 16385))
		check(err)
		check(r.Close())
		var reply struct {
			Socket   string
			Identity *host.Identity
			Error    string
		}
		check(json.Unmarshal(data, &reply))
		valid := len(args) == 0 || len(args) == 2 && filepath.IsAbs(args[1])
		if valid {
			if reply.Error != "" || (reply.Identity.GetWorkspaceId() != "") != (len(args) > 0) {
				t.Fatalf("wrong role: %s", data)
			}
			conn, err := host.Connect(ctx, reply.Socket, reply.Identity)
			check(err)
			peer := host.NewHostClient(conn)
			if len(args) == 0 {
				_, err = peer.Inspect(ctx, &host.InspectRequest{View: host.InspectRequest_WORKSPACES})
				check(err)
			} else {
				s, err := peer.Execute(ctx)
				check(err)
				check(s.Send(&host.ExecuteRequest{Frame: &host.ExecuteRequest_Launch{Launch: &host.Launch{OperationId: "id", Workspace: args[1], Command: host.Launch_RUN, NoConfig: true}}}))
				if _, err = s.Recv(); err == nil {
					t.Fatal("missing installation accepted")
				}
			}
			check(conn.Close())
		} else if reply.Error == "" || reply.Identity != nil {
			t.Fatalf("accepted invalid startup %v", args)
		}
		err = cmd.Wait()
		if (err == nil) != valid || ctx.Err() != nil || logs.Len() != 0 {
			t.Fatalf("startup %v: %v, output: %q", args, err, logs.Bytes())
		}
	}
}
