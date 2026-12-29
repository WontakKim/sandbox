package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strconv"
	"strings"
	"syscall"
	"time"

	client "github.com/containerd/containerd/v2/client"
	"golang.org/x/sys/unix"
)

const (
	storeDir = stateDir + "/data"
	fifoDir  = "/run/sbx-fifos"
	socket   = "/containerd.sock"
	bootFile = stateDir + "/boot"
)

type bootRecord struct {
	Generation string
	Daemon     identityStamp
	Mounts     []share
	SSH        bool
}

type machine struct {
	*client.Client
	bootRecord
	home string
}

func proc(pid int, name string) string { return fmt.Sprintf("/proc/%d/%s", pid, name) }

func stamp(pid int) (identityStamp, error) {
	s := identityStamp{PID: pid}
	data, err := os.ReadFile(proc(pid, "stat"))
	if err != nil {
		return s, err
	}
	s.Start, err = startTime(string(data))
	if err != nil {
		return s, err
	}
	s.Namespace, err = os.Readlink(proc(pid, "ns/pid"))
	if err != nil {
		return s, err
	}
	data, err = os.ReadFile(proc(pid, "cgroup"))
	if err != nil {
		return s, err
	}
	group, ok := strings.CutPrefix(strings.TrimSpace(string(data)), "0::/")
	if !ok || strings.ContainsRune(group, '\n') {
		return s, conflict
	}
	s.Group = "/" + group
	return s, nil
}

func sameFile(a, b string) bool {
	x, err := os.Stat(a)
	if err != nil {
		return false
	}
	y, err := os.Stat(b)
	return err == nil && os.SameFile(x, y)
}

func current(s identityStamp, exe string) bool {
	now, err := stamp(s.PID)
	return err == nil && now == s && sameFile(proc(s.PID, "exe"), exe)
}

// Match the provisioned root mount itself, not an executable name or argv.
func anchorPID(home string) (int, error) {
	if exe, err := os.Readlink("/proc/1/exe"); err != nil || exe != "/sbin/vminitd" {
		return 0, conflict
	}
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return 0, err
	}
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil || pid <= 1 || !sameFile(proc(pid, "root"), strings.TrimSuffix(home, anchorTools)) {
			continue
		}
		status, err := os.ReadFile(proc(pid, "status"))
		if err != nil {
			continue
		}
		for line := range strings.Lines(string(status)) {
			f := strings.Fields(line)
			if len(f) >= 3 && f[0] == "NSpid:" && f[len(f)-1] == "1" && sameFile(proc(pid, "ns/net"), "/proc/1/ns/net") {
				return pid, nil
			}
		}
	}
	return 0, conflict
}

func openMount(root int, path string) (int, error) {
	return unix.Openat2(root, path[1:], &unix.OpenHow{Flags: unix.O_PATH | unix.O_CLOEXEC, Resolve: unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS})
}

func mountAnchor(pid int, r request) error {
	table, err := os.ReadFile(proc(pid, "mountinfo"))
	if err != nil {
		return err
	}
	sources, err := anchorSources(string(table), r.Mounts)
	if err != nil {
		return err
	}
	device := sources[dataMount]
	root, err := unix.Open(proc(pid, "root"), unix.O_PATH|unix.O_DIRECTORY|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer unix.Close(root)
	fd, err := openMount(root, dataMount)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	var disk, node unix.Stat_t
	if unix.Fstat(fd, &disk) != nil || unix.Lstat(device, &node) != nil || node.Mode&unix.S_IFMT != unix.S_IFBLK || node.Rdev != disk.Dev {
		return unsafeMount
	}
	if err := os.Mkdir(storeDir, 0700); err != nil {
		return err
	}
	if err := unix.Mount(device, storeDir, "ext4", 0, ""); err != nil {
		return err
	}
	entries, err := os.ReadDir(storeDir)
	if err != nil {
		return err
	}
	for _, entry := range entries {
		if !entry.IsDir() || entry.Name() != "lost+found" && entry.Name() != "containerd" {
			return conflict
		}
	}
	for _, m := range workspaceShares(r.Mounts) {
		fd, err := openMount(root, m.Destination)
		if err != nil {
			return err
		}
		err = pinMount(fd, m, sources[m.Destination])
		unix.Close(fd)
		if err != nil {
			return err
		}
	}
	for _, p := range []string{"/etc/hosts", "/etc/resolv.conf"} {
		fd, err := openMount(root, p)
		if err != nil {
			return err
		}
		defer unix.Close(fd)
		var info unix.Stat_t
		if unix.Fstat(fd, &info) != nil || info.Mode&unix.S_IFMT != unix.S_IFREG || info.Size > maxRequest {
			return unsafeMount
		}
		data, err := os.ReadFile(descriptor(fd))
		if err != nil || len(data) == 0 {
			return unsafeMount
		}
		if err := os.WriteFile(sharePath(p), data, 0644); err != nil {
			return err
		}
	}
	if r.SSH {
		fd, err := openMount(root, agentSocket)
		if err != nil {
			return err
		}
		defer unix.Close(fd)
		entries, err := os.ReadDir("/run/sockets")
		if err != nil {
			return err
		}
		for _, entry := range entries {
			candidate := "/run/sockets/" + entry.Name()
			if strings.HasSuffix(candidate, ".sock") && sameFile(candidate, descriptor(fd)) {
				return pinMount(fd, share{agentSocket, "socket", false}, candidate)
			}
		}
		return unsafeMount
	}
	return nil
}

func descriptor(fd int) string { return fmt.Sprintf("/proc/self/fd/%d", fd) }

func pinMount(anchor int, m share, source string) error {
	// A bind of the foreign namespace's descriptor fails with EINVAL. Pin
	// the corresponding VM-root object and require the same device and inode.
	fd, err := unix.Openat2(unix.AT_FDCWD, source, &unix.OpenHow{Flags: unix.O_PATH | unix.O_CLOEXEC, Resolve: unix.RESOLVE_NO_SYMLINKS})
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	var s unix.Stat_t
	if !sameFile(descriptor(fd), descriptor(anchor)) || unix.Fstat(fd, &s) != nil {
		return unsafeMount
	}
	if m.Kind != "socket" {
		var fs unix.Statfs_t
		if unix.Fstatfs(anchor, &fs) != nil || fs.Type != unix.FUSE_SUPER_MAGIC || (fs.Flags&unix.ST_RDONLY == 0) != m.Writable {
			return unsafeMount
		}
	}
	if m.Kind == "directory" && s.Mode&unix.S_IFMT != unix.S_IFDIR || m.Kind == "file" && s.Mode&unix.S_IFMT != unix.S_IFREG ||
		m.Kind == "socket" && (s.Mode != unix.S_IFSOCK|0600 || s.Uid != 0 || s.Gid != 0) {
		return unsafeMount
	}
	target := sharePath(m.Destination)
	if m.Kind == "directory" {
		if err := os.Mkdir(target, 0700); err != nil {
			return err
		}
	} else if err := os.WriteFile(target, nil, 0600); err != nil {
		return err
	}
	return unix.Mount(descriptor(fd), target, "", unix.MS_BIND, "")
}

func bootstrap(ctx context.Context, home string, r request) (reply, error) {
	pid, err := anchorPID(home)
	if err != nil {
		return nil, err
	}
	if err := os.Mkdir(stateDir, 0700); err != nil {
		return nil, err
	}
	if err := mountAnchor(pid, r); err != nil {
		return nil, err
	}
	if err := os.Mkdir(home+"/pipes", 0700); err != nil {
		return nil, err
	}
	if err := os.Symlink(home+"/pipes", fifoDir); err != nil {
		return nil, err
	}
	cmd := exec.Command(home+"/containerd", "--root", storeDir+"/containerd", "--state", stateDir+"/runtime", "--address", home+socket, "--log-level", "warn")
	cmd.Env = []string{"PATH=" + home + ":/usr/local/bin:/usr/bin:/bin:/sbin", "TMPDIR=/tmp"}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	defer cmd.Process.Release()
	daemon, err := stamp(cmd.Process.Pid)
	if err != nil {
		return nil, err
	}
	b := bootRecord{r.Generation, daemon, r.Mounts, r.SSH}
	if err := writeJSON(bootFile, b); err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	for {
		if !current(daemon, home+"/containerd") {
			return nil, conflict
		}
		if _, err := os.Stat(home + socket); err == nil {
			break
		}
		if err := pause(ctx); err != nil {
			return nil, err
		}
	}
	c, err := connect(home)
	if err != nil {
		return nil, err
	}
	defer c.Close()
	version, err := c.Version(ctx)
	if err != nil || strings.TrimPrefix(version.Version, "v") != "2.2.10" {
		return nil, conflict
	}
	m := machine{c, b, home}
	if _, err := m.inventory(ctx, true); err != nil {
		return nil, err
	}
	return reply{"state": "ready"}, nil
}

func connect(home string) (*client.Client, error) {
	return client.New(home+socket, client.WithTimeout(5*time.Second))
}

func (m machine) shutdown(ctx context.Context) (reply, error) {
	active, err := m.inventory(ctx, false)
	if err != nil {
		return nil, err
	}
	if len(active.Containers) != 0 {
		return nil, conflict
	}
	fd, err := unix.PidfdOpen(m.Daemon.PID, 0)
	if err != nil {
		return nil, err
	}
	defer unix.Close(fd)
	if !current(m.Daemon, m.home+"/containerd") {
		return nil, conflict
	}
	if err := unix.PidfdSendSignal(fd, unix.SIGTERM, nil, 0); err != nil {
		return nil, err
	}
	for {
		_, err := os.Stat(proc(m.Daemon.PID, "stat"))
		if errors.Is(err, os.ErrNotExist) {
			break
		}
		if err != nil {
			return nil, err
		}
		if err := pause(ctx); err != nil {
			return nil, err
		}
	}
	unix.Sync()
	if err := unix.Unmount(storeDir, 0); err != nil {
		return nil, err
	}
	return reply{"state": "stopped"}, nil
}
