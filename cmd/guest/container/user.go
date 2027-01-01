package container

import (
	"bufio"
	"errors"
	"os"
	"slices"
	"strconv"
	"strings"

	specs "github.com/opencontainers/runtime-spec/specs-go"

	"sbx/proto/guest"
)

const (
	Project  = "/workspace"
	Settings = Project + "/.sbx"
	Agent    = "/var/host-services/ssh-auth.sock"
	Init     = "/.sbx-guest"
)

type User = specs.User

func Sandbox(root, name string) (User, error) {
	var u User
	invalid := errors.New("image requires a unique non-root sandbox user with home /home/sandbox")
	if name != "sandbox" {
		return u, invalid
	}
	for _, p := range []string{"/etc", "/etc/passwd"} {
		st, err := os.Lstat(root + p)
		if err != nil || p == "/etc" && !st.IsDir() || p == "/etc/passwd" && !st.Mode().IsRegular() {
			return u, invalid
		}
	}
	f, err := os.Open(root + "/etc/passwd")
	if err != nil {
		return u, err
	}
	defer f.Close()
	lines := bufio.NewScanner(f)
	for lines.Scan() {
		fields := strings.Split(lines.Text(), ":")
		if fields[0] != name {
			continue
		}
		if u.UID != 0 || len(fields) != 7 || fields[5] != "/home/sandbox" {
			return User{}, invalid
		}
		uid, e1 := strconv.ParseUint(fields[2], 10, 32)
		gid, e2 := strconv.ParseUint(fields[3], 10, 32)
		if e1 != nil || e2 != nil || uid == 0 || gid == 0 || uid == 0xffffffff || gid == 0xffffffff {
			return User{}, invalid
		}
		u = User{UID: uint32(uid), GID: uint32(gid)}
	}
	if err := lines.Err(); err != nil {
		return User{}, err
	}
	if u.UID == 0 {
		return u, invalid
	}
	return u, nil
}

func Workload(u User, r *guest.Process, ssh bool) (*specs.Process, error) {
	if u.UID == 0 || u.GID == 0 || len(r.Args) == 0 || r.Args[0] == "" ||
		r.WorkingDirectory != "" && r.WorkingDirectory != Project || r.Environment["HOME"] != "/home/sandbox" ||
		r.Environment["PATH"] == "" {
		return nil, errors.New("invalid sandbox command, directory or environment")
	}
	for _, arg := range r.Args {
		if strings.ContainsRune(arg, 0) {
			return nil, errors.New("invalid argument")
		}
	}
	var env []string
	for k, v := range r.Environment {
		if k == "" || strings.ContainsAny(k, "=\x00") || strings.ContainsRune(v, 0) {
			return nil, errors.New("invalid environment entry")
		}
		if k != "SSH_AUTH_SOCK" {
			env = append(env, k+"="+v)
		}
	}
	if ssh {
		env = append(env, "SSH_AUTH_SOCK="+Agent)
	}
	slices.Sort(env)
	return &specs.Process{Args: r.Args, Env: env, User: u, Cwd: Project, Terminal: r.Terminal != nil, NoNewPrivileges: true, Capabilities: &specs.LinuxCapabilities{}}, nil
}
