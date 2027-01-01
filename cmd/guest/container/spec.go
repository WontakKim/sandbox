package container

import (
	"context"
	"fmt"

	"github.com/containerd/containerd/v2/contrib/seccomp"
	"github.com/containerd/containerd/v2/core/containers"
	"github.com/containerd/containerd/v2/pkg/namespaces"
	"github.com/containerd/containerd/v2/pkg/oci"
	specs "github.com/opencontainers/runtime-spec/specs-go"

	"sbx/proto/guest"
)

func Source(dir string, i int) string { return fmt.Sprintf("%s/source-%d", dir, i) }

func Spec(id, dir string, bindings []*guest.Mount, ssh bool) (*specs.Spec, error) {
	ctx := namespaces.WithNamespace(context.Background(), "sbx")
	spec, err := oci.GenerateSpecWithPlatform(ctx, nil, "linux/arm64", &containers.Container{ID: id}, oci.WithHostNamespace(specs.NetworkNamespace))
	if err != nil {
		return nil, err
	}
	spec.Root.Path = "rootfs"
	spec.Process = &specs.Process{Args: []string{Init, "init"}, Cwd: "/", NoNewPrivileges: true, Capabilities: &specs.LinuxCapabilities{}}
	spec.Linux.Seccomp = seccomp.DefaultProfile(spec)
	bind := func(source, target string, writable bool) {
		options := []string{"bind", "nodev", "nosuid"}
		if !writable {
			options = append(options, "ro")
		}
		spec.Mounts = append(spec.Mounts, specs.Mount{Type: "bind", Source: source, Destination: target, Options: options})
	}
	bind("/opt/sbx-guest", Init, false)
	bind(dir+"/git", GitDir, false)
	for _, p := range []string{"/etc/hosts", "/etc/resolv.conf"} {
		bind(p, p, false)
	}
	for i, m := range bindings {
		bind(Source(dir, i), m.Target, m.Writable)
	}
	if ssh {
		bind(dir+"/agent.sock", Agent, false)
	}
	return spec, nil
}
