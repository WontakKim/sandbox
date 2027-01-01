package bootstrap

const (
	Storage      = "/run/storage"
	WorkerSocket = "/run/buildkit.sock"
)

func BuilderArgs() []string {
	return []string{
		"--addr=unix://" + WorkerSocket,
		"--root=" + Storage + "/worker",
		"--oci-worker=true",
		"--containerd-worker=false",
		"--oci-worker-snapshotter=overlayfs",
		"--oci-worker-binary=/opt/runc",
		"--oci-worker-net=host",
		"--oci-worker-platform=linux/arm64",
	}
}
