package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/containerd/containerd/v2/contrib/seccomp"
	"github.com/containerd/containerd/v2/core/containers"
	"github.com/containerd/containerd/v2/pkg/oci"
	specs "github.com/opencontainers/runtime-spec/specs-go"
)

const (
	stateDir = "/run/sbx"
	program  = tools + "/sbx-guest"
)

func toolDir(container string) string { return stateDir + "/task-" + container }
func sharePath(destination string) string {
	return fmt.Sprintf("%s/share-%x", stateDir, sha256.Sum256([]byte(destination)))
}

func taskSpec(ctx context.Context, id string, grants []share, ssh bool) (*specs.Spec, error) {
	s, err := oci.GenerateSpecWithPlatform(ctx, nil, "linux/arm64", &containers.Container{ID: id}, oci.WithHostNamespace(specs.NetworkNamespace))
	if err != nil {
		return nil, err
	}
	s.Process = &specs.Process{Args: []string{program, "init"}, Cwd: "/", NoNewPrivileges: true, Capabilities: &specs.LinuxCapabilities{Bounding: []string{"CAP_SETUID", "CAP_SETGID"}}}
	s.Linux.Seccomp = seccomp.DefaultProfile(s)
	bind := func(source, target string, writable bool) {
		opts := []string{"bind", "nosuid", "nodev"}
		if !writable {
			opts = append(opts, "ro")
		}
		s.Mounts = append(s.Mounts, specs.Mount{Type: "bind", Source: source, Destination: target, Options: opts})
	}
	bind(toolDir(id), tools, false)
	for _, g := range workspaceShares(grants) {
		bind(sharePath(g.Destination), g.Destination, g.Writable)
	}
	for _, p := range []string{"/etc/hosts", "/etc/resolv.conf"} {
		bind(sharePath(p), p, false)
	}
	if ssh {
		bind(sharePath(agentSocket), agentSocket, false)
	}
	return s, nil
}

// Only the static gate runs with authority to drop credentials. Neither user
// arguments nor image environment variables reach this privileged exec.
func gateSpec(process string) *specs.Process {
	caps := []string{"CAP_SETUID", "CAP_SETGID"}
	return &specs.Process{Terminal: true, Args: []string{program, "gate", process}, Cwd: "/", NoNewPrivileges: true,
		Capabilities: &specs.LinuxCapabilities{Bounding: caps, Permitted: caps, Effective: caps}}
}

type command struct {
	UID, GID  int
	Args, Env []string
}

func buildCommand(uid, gid int, base, args []string, values map[string]string, ssh bool) (command, error) {
	cmd := command{UID: uid, GID: gid, Args: args}
	if uid < 1 || gid < 1 || len(args) == 0 {
		return cmd, invalid
	}
	env := map[string]string{}
	for _, entry := range base {
		k, v, ok := strings.Cut(entry, "=")
		if !ok || k == "" || strings.ContainsRune(entry, 0) {
			return cmd, badImage
		}
		env[k] = v
	}
	if env["HOME"] != "/home/sandbox" || env["PATH"] == "" {
		return cmd, badImage
	}
	for k, v := range values {
		env[k] = v
	}
	delete(env, "SSH_AUTH_SOCK")
	if ssh {
		env["SSH_AUTH_SOCK"] = agentSocket
	}
	for k, v := range env {
		cmd.Env = append(cmd.Env, k+"="+v)
	}
	sort.Strings(cmd.Env)
	return cmd, nil
}

func writeJSON(path string, value any) error {
	file, err := os.CreateTemp(filepath.Dir(path), ".write-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if err := errors.Join(json.NewEncoder(file).Encode(value), file.Close()); err != nil {
		return err
	}
	return os.Rename(file.Name(), path)
}

func readJSON(path string, target any) error {
	data, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(data, target)
}

func pause(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-time.After(25 * time.Millisecond):
		return nil
	}
}

// Revoke before waiting for a release RPC to drop its lock. Removing the
// pending file competes atomically with renaming it into the gate's view.
func cancelPending(path, pending, generation, container string) error {
	var rec receipt
	if err := readJSON(path, &rec); errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	if rec.Generation != generation || rec.Container != container {
		return conflict
	}
	if err := os.Remove(pending); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	return nil
}

func waitForPermit(ctx context.Context, path string) (command, error) {
	var cmd command
	for {
		err := readJSON(path, &cmd)
		if !errors.Is(err, os.ErrNotExist) {
			return cmd, err
		}
		if err := pause(ctx); err != nil {
			return cmd, err
		}
	}
}
