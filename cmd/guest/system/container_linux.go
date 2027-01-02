package system

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"strconv"
	"time"

	"github.com/mdlayher/vsock"
	"golang.org/x/sys/unix"

	"sbx/cmd/guest/bootstrap"
	"sbx/cmd/guest/container"
	"sbx/cmd/guest/process"
	"sbx/cmd/guest/share"
	"sbx/proto"
	"sbx/proto/guest"
)

type instance struct {
	id, dir, storage string
	user             container.User
	pins             []string
	overlay, created bool
	closeAgent       func()
	unmountFiles     func() error
	done             chan struct{}
}

func runc(args ...string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "/opt/runc", args...)
	var data []byte
	var err error
	// Never give the long-lived init an os/exec capture pipe.
	if args[0] == "state" {
		data, err = cmd.Output()
	} else {
		err = cmd.Run()
	}
	if err != nil {
		return nil, fmt.Errorf("runc %s: %w", args[0], err)
	}
	return data, nil
}

func (m *linuxMachine) create(r *guest.CreateContainer, files *share.Files) (err error) {
	id := r.ContainerId
	if r.AgentPort != 0 && !agentAllowed(r.AgentPort) {
		return errors.New("invalid agent port")
	}
	// Agent and console socket names must fit sockaddr_un even with long IDs.
	dir, err := os.MkdirTemp("/run/containers", "ct-")
	if err != nil {
		return err
	}
	c := &instance{id: id, dir: dir, storage: bootstrap.Storage + "/" + id}
	if err = os.Mkdir(c.storage, 0700); err != nil {
		return errors.Join(err, os.Remove(dir))
	}
	defer func() {
		if err != nil {
			err = errors.Join(err, c.remove())
		}
	}()
	root := c.dir + "/rootfs"
	for _, dir := range []string{c.storage + "/upper", c.storage + "/work", root, c.dir + "/git"} {
		if err = os.Mkdir(dir, 0755); err != nil {
			return err
		}
	}
	options := "lowerdir=" + lower(r.ManifestDigest) + ",upperdir=" + c.storage + "/upper,workdir=" + c.storage + "/work"
	if err = unix.Mount("overlay", root, "overlay", unix.MS_NODEV|unix.MS_NOSUID, options); err != nil {
		return fmt.Errorf("mount overlay: %w", err)
	}
	c.overlay = true
	c.user, err = container.Sandbox(root, r.User)
	if err != nil {
		return err
	}
	mounts, err := container.Bindings(root, r.Mounts)
	if err != nil {
		return err
	}
	fileDir := c.dir + "/files"
	if files != nil {
		c.unmountFiles, err = files.Mount(fileDir, c.user)
		if err != nil {
			return fmt.Errorf("mount approved files: %w", err)
		}
	}
	for i, b := range mounts {
		dir := fileDir
		if b.Kind != guest.Mount_FILE {
			dir, err = m.share(b.Tag, b.Writable || b.Target == container.Settings)
			if err != nil {
				return err
			}
		}
		dst := container.Source(c.dir, i)
		if err := pin(dir, b, dst); err != nil {
			return fmt.Errorf("pin approved mount: %w", err)
		}
		c.pins = append(c.pins, dst)
	}
	if r.AgentPort != 0 {
		if err := c.agent(r.AgentPort); err != nil {
			return err
		}
	}
	spec, err := container.Spec(id, c.dir, mounts, c.closeAgent != nil)
	if err != nil {
		return err
	}
	trust, err := container.Trust(root, c.dir, r)
	if err != nil {
		return err
	}
	if trust != nil {
		spec.Mounts = append(spec.Mounts, *trust)
	}
	data, err := json.Marshal(spec)
	if err != nil {
		return err
	}
	if err = os.WriteFile(c.dir+"/config.json", data, 0600); err != nil {
		return err
	}
	if _, err = runc("create", "--bundle", c.dir, id); err != nil {
		return err
	}
	c.created = true
	state, err := runc("state", id)
	if err != nil {
		return err
	}
	var st struct {
		Pid    int
		Status string
	}
	if json.Unmarshal(state, &st) != nil || st.Pid < 2 || st.Status != "created" {
		return errors.New("invalid runc container state")
	}
	init, err := os.FindProcess(st.Pid)
	if err != nil {
		return err
	}
	c.done = make(chan struct{})
	go func() { init.Wait(); close(c.done) }()
	if _, err = runc("start", id); err != nil {
		return err
	}
	if err = c.verify(st.Pid, mounts); err != nil {
		return err
	}
	m.mu.Lock()
	m.containers[id] = c
	m.mu.Unlock()
	return nil
}

func (c *instance) verify(pid int, mounts []*guest.Mount) error {
	proc := "/proc/" + strconv.Itoa(pid)
	table, err := bootstrap.Read(proc + "/mountinfo")
	if err != nil {
		return err
	}
	if err = container.VerifyMounts(table, mounts); err != nil {
		return err
	}
	for i, b := range mounts {
		source, err := os.Stat(c.pins[i])
		if err != nil {
			return err
		}
		target, err := os.Stat(proc + "/root" + b.Target)
		if err != nil || !os.SameFile(source, target) {
			return errors.New("unexpected bind source identity")
		}
	}
	group, err := bootstrap.Read(proc + "/cgroup")
	if err != nil || group != "0::/sbx/"+c.id {
		return errors.New("unexpected init cgroup")
	}
	return nil
}

func pin(dir string, b *guest.Mount, dst string) error {
	root, err := unix.Open(dir, unix.O_DIRECTORY|unix.O_PATH|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer unix.Close(root)
	path := b.RelativePath
	if b.Kind == guest.Mount_FILE {
		path = b.FileId
	} else if path == "" {
		path = "."
	}
	fd, err := unix.Openat2(root, path, &unix.OpenHow{
		Flags:   unix.O_PATH | unix.O_CLOEXEC,
		Resolve: unix.RESOLVE_BENEATH | unix.RESOLVE_NO_SYMLINKS | unix.RESOLVE_NO_XDEV,
	})
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	var st unix.Stat_t
	if err = unix.Fstat(fd, &st); err != nil {
		return err
	}
	switch {
	case b.Kind == guest.Mount_FILE && st.Mode&unix.S_IFMT == unix.S_IFREG:
		err = os.WriteFile(dst, nil, 0600)
	case b.Kind != guest.Mount_FILE && st.Mode&unix.S_IFMT == unix.S_IFDIR:
		err = os.Mkdir(dst, 0700)
	default:
		return errors.New("wrong approved mount type")
	}
	if err != nil {
		return err
	}
	return unix.Mount(fmt.Sprintf("/proc/self/fd/%d", fd), dst, "", unix.MS_BIND, "")
}

func (c *instance) agent(port uint32) error {
	path := c.dir + "/agent.sock"
	l, err := net.Listen("unix", path)
	if err != nil {
		return err
	}
	if err := os.Chmod(path, 0600); err != nil {
		l.Close()
		return err
	}
	if err := os.Chown(path, int(c.user.UID), int(c.user.GID)); err != nil {
		l.Close()
		return err
	}
	c.closeAgent = relay(l, func(ctx context.Context) (duplex, error) { return vsock.DialContext(ctx, vsock.Host, port, nil) })
	return nil
}

func (c *instance) remove() error {
	if c.closeAgent != nil {
		c.closeAgent()
	}
	if c.created {
		if c.done != nil {
			select {
			case <-c.done:
			default:
				if _, err := runc("kill", c.id, "TERM"); err != nil {
					return err
				}
				select {
				case <-c.done:
				case <-time.After(2 * time.Second):
					if _, err := runc("kill", c.id, "KILL"); err != nil {
						return err
					}
				}
			}
		}
		if _, err := runc("delete", "--force", c.id); err != nil {
			return err
		}
		if c.done != nil {
			select {
			case <-c.done:
			case <-time.After(5 * time.Second):
				return errors.New("container init did not exit")
			}
		}
	}
	for _, p := range c.pins {
		if err := unix.Unmount(p, 0); err != nil {
			return err
		}
	}
	if c.unmountFiles != nil {
		if err := c.unmountFiles(); err != nil {
			return err
		}
	}
	if c.overlay {
		if err := unix.Unmount(c.dir+"/rootfs", 0); err != nil {
			return err
		}
	}
	return errors.Join(os.RemoveAll(c.dir), os.RemoveAll(c.storage))
}

func (m *linuxMachine) stop(id string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if err := m.containers[id].remove(); err != nil {
		return err
	}
	delete(m.containers, id)
	return nil
}

func (m *linuxMachine) execute(ctx context.Context, r *guest.Process, stream guest.Guest_ExecuteServer) (exit *rpc.Exit, err error) {
	m.mu.RLock()
	c := m.containers[r.ContainerId]
	m.mu.RUnlock()
	select {
	case <-c.done:
		return nil, errors.New("container init exited")
	default:
	}
	spec, err := container.Workload(c.user, r, c.closeAgent != nil)
	if err != nil {
		return nil, err
	}
	remove, err := container.InstallGit(c.dir+"/git", spec, r)
	if err != nil {
		return nil, err
	}
	defer func() { err = errors.Join(err, remove()) }()
	exit, err = process.Run(ctx, c.dir, r, spec, stream)
	select {
	case <-c.done:
		return nil, errors.New("container init exited")
	default:
		return exit, err
	}
}
