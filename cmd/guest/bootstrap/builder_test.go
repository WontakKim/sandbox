package bootstrap

import (
	"slices"
	"strings"
	"testing"
)

func TestDisposableWorker(t *testing.T) {
	args := BuilderArgs()
	for _, want := range []string{
		"--addr=unix:///run/buildkit.sock",
		"--root=/run/storage/worker",
		"--oci-worker=true",
		"--containerd-worker=false",
		"--oci-worker-snapshotter=overlayfs",
		"--oci-worker-binary=/opt/runc",
		"--oci-worker-platform=linux/arm64",
	} {
		if !slices.Contains(args, want) {
			t.Error("missing", want)
		}
	}
}

func TestBuilderGCUsesUpstreamPolicy(t *testing.T) {
	for _, arg := range BuilderArgs() {
		if strings.HasPrefix(arg, "--oci-worker-gc") {
			t.Fatal("unexpected GC override:", arg)
		}
	}
}
