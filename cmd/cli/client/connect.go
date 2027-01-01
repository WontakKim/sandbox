package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/host"
)

func isUnconfirmed(err error) bool {
	return err == io.EOF || status.Code(err) == codes.Unavailable
}

// The sibling resolves the owner. It may itself become the workspace Host,
// so the CLI owns neither its lifetime nor the socket's cleanup.
func Connect(ctx context.Context, workspace string) (*grpc.ClientConn, error) {
	home := os.Getenv("HOME")
	if !filepath.IsAbs(home) {
		return nil, errors.New("HOME must be an absolute directory")
	}
	self, err := os.Executable()
	if err != nil {
		return nil, err
	}
	self, err = filepath.EvalSymlinks(self)
	if err != nil {
		return nil, err
	}
	reader, writer, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer reader.Close()
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := exec.Command(filepath.Join(filepath.Dir(self), "sbx-host"))
	if workspace != "" {
		cmd.Args = append(cmd.Args, "--workspace", workspace)
	}
	cmd.Dir = "/"
	cmd.Env = []string{"HOME=" + home, "PATH=/usr/bin:/bin:/usr/sbin:/sbin"}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.ExtraFiles = []*os.File{writer}
	err = cmd.Start()
	writer.Close()
	if err != nil {
		return nil, fmt.Errorf("cannot start sbx-host; check your sbx installation: %w", err)
	}
	go cmd.Wait()
	stop := context.AfterFunc(ctx, func() { reader.Close() })
	defer stop()
	const limit = 16 << 10
	data, err := io.ReadAll(io.LimitReader(reader, limit+1))
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	if err != nil {
		return nil, err
	}
	var ready struct {
		Socket   string         `json:"socket"`
		Identity *host.Identity `json:"identity"`
		Error    string         `json:"error"`
	}
	if len(data) > limit || !bytes.HasSuffix(data, []byte("\n")) || bytes.Count(data, []byte("\n")) != 1 || json.Unmarshal(data, &ready) != nil {
		return nil, errors.New("invalid startup reply from sbx-host")
	}
	if ready.Error != "" {
		return nil, errors.New(ready.Error)
	}
	if (workspace != "") != (ready.Identity.GetWorkspaceId() != "") {
		return nil, errors.New("unexpected workspace in startup reply from sbx-host")
	}
	return host.Connect(ctx, ready.Socket, ready.Identity)
}
