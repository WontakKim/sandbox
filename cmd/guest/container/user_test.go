package container

import (
	"os"
	"slices"
	"testing"

	"sbx/proto/guest"
)

func TestSandboxUser(t *testing.T) {
	root := t.TempDir()
	if err := os.Mkdir(root+"/etc", 0755); err != nil {
		t.Fatal(err)
	}
	const valid = "sandbox:x:1081:1082::/home/sandbox:/bin/sh\n"
	write := func(data string) {
		t.Helper()
		if err := os.WriteFile(root+"/etc/passwd", []byte(data), 0644); err != nil {
			t.Fatal(err)
		}
	}
	write("root:x:0:0::/root:/bin/sh\n" + valid)
	u, err := Sandbox(root, "sandbox")
	if err != nil || u.UID != 1081 || u.GID != 1082 {
		t.Fatal(u, err)
	}
	if _, err := Sandbox(root, "root"); err == nil {
		t.Fatal("permitted root")
	}
	for _, bad := range []string{
		"",
		valid + valid,
		"sandbox:x:0:1::/home/sandbox:/bin/sh",
		"sandbox:x:1:0::/home/sandbox:/bin/sh",
		"sandbox:x:1:4294967295::/home/sandbox:/bin/sh",
		"sandbox:x:3:8::/root:/bin/sh",
	} {
		write(bad)
		if _, err := Sandbox(root, "sandbox"); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
	if err := os.Rename(root+"/etc/passwd", root+"/etc/base"); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("base", root+"/etc/passwd"); err != nil {
		t.Fatal(err)
	}
	if _, err := Sandbox(root, "sandbox"); err == nil {
		t.Fatal("followed passwd symlink")
	}
}

func TestWorkload(t *testing.T) {
	env := map[string]string{"HOME": "/home/sandbox", "PATH": "/bin", "SSH_AUTH_SOCK": "/unsafe", "GIT_AUTHOR_NAME": "guest name"}
	request := &guest.Process{Args: []string{"git", "a b"}, Environment: env}
	u := User{UID: 12, GID: 18}
	for _, ssh := range []bool{true, false} {
		p, err := Workload(u, request, ssh)
		if err != nil || p.User.UID != 12 || p.User.GID != 18 || !p.NoNewPrivileges || p.Capabilities == nil ||
			len(p.Capabilities.Effective)+len(p.Capabilities.Bounding) != 0 || p.Cwd != "/workspace" ||
			!slices.Equal(p.Args, request.Args) {
			t.Fatalf("%+v: %v", p, err)
		}
		if slices.Contains(p.Env, "SSH_AUTH_SOCK=/unsafe") ||
			slices.Contains(p.Env, "SSH_AUTH_SOCK=/var/host-services/ssh-auth.sock") != ssh ||
			!slices.Contains(p.Env, "GIT_AUTHOR_NAME=guest name") {
			t.Fatal(p.Env)
		}
	}
	for key, value := range map[string]string{"HOME": "/root", "PATH": "", "X=Y": "z", "Y": "nul\x00"} {
		old := env[key]
		env[key] = value
		if _, err := Workload(u, request, false); err == nil {
			t.Errorf("accepted %s", key)
		}
		if old == "" {
			delete(env, key)
		} else {
			env[key] = old
		}
	}
}
