package container

import (
	"slices"
	"testing"

	specs "github.com/opencontainers/runtime-spec/specs-go"
)

func TestIsolatedContainer(t *testing.T) {
	b, err := Bindings(t.TempDir(), grants())
	if err != nil {
		t.Fatal(err)
	}
	s, err := Spec("abc", "/run/ct", b, true)
	if err != nil {
		t.Fatal(err)
	}
	if !s.Process.NoNewPrivileges || !slices.Equal(s.Process.Args, []string{
		"/.sbx-guest",
		"init",
	}) ||
		s.Linux.CgroupsPath != "/sbx/abc" || s.Linux.Seccomp == nil {
		t.Fatal("missing private init, cgroup or seccomp")
	}
	for _, ns := range []specs.LinuxNamespaceType{specs.PIDNamespace, specs.IPCNamespace, specs.MountNamespace, specs.UTSNamespace, specs.NetworkNamespace} {
		if slices.ContainsFunc(s.Linux.Namespaces, func(n specs.LinuxNamespace) bool {
			return n.Type == ns &&
				n.Path == ""
		}) == (ns == specs.NetworkNamespace) {
			t.Errorf("namespace %s", ns)
		}
	}
	want := map[string]bool{"/workspace": false, "/workspace/.sbx": true, "/mnt/share 1": true, "/etc/resolv.conf": true, "/etc/hosts": true, Agent: true, GitDir: true, Init: true}
	for _, m := range s.Mounts {
		if ro, ok := want[m.Destination]; ok {
			if ro != slices.Contains(m.Options, "ro") || !slices.Contains(m.Options, "nodev") || !slices.Contains(m.Options, "nosuid") {
				t.Error(m)
			}
			delete(want, m.Destination)
		}
	}
	if len(want) > 0 {
		t.Fatal(want)
	}
}
