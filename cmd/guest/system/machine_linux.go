package system

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"

	"golang.org/x/sys/unix"

	"sbx/cmd/guest/bootstrap"
	"sbx/cmd/guest/container"
	"sbx/cmd/guest/image"
	"sbx/proto/guest"
)

type linuxMachine struct {
	mode       guest.Mode
	mounted    bool
	worker     *builder
	shares     map[string]bool
	roots      []string
	mu         sync.RWMutex
	containers map[string]*instance
}

func (m *linuxMachine) configure(ctx context.Context, cfg *guest.Configure) error {
	if err := bootstrap.Configure(ctx, m.mode, cfg); err != nil {
		return err
	}
	m.mounted = true
	if m.mode == guest.Mode_BUILDER {
		worker, err := startBuilder(ctx)
		if err != nil {
			return err
		}
		m.worker = worker
	}
	return nil
}

func (m *linuxMachine) share(tag string, writable bool) (string, error) {
	if !bootstrap.ValidID(tag) {
		return "", errors.New("invalid VirtioFS tag")
	}
	dir := "/run/shares/" + tag
	if rw, ok := m.shares[tag]; ok {
		if writable != rw {
			return "", errors.New("incompatible VirtioFS grant")
		}
		return dir, nil
	}
	if err := os.Mkdir(dir, 0700); err != nil {
		return "", err
	}
	flags := uintptr(unix.MS_NODEV | unix.MS_NOSUID)
	if !writable {
		flags |= unix.MS_RDONLY
	}
	if err := unix.Mount(tag, dir, "virtiofs", flags, ""); err != nil {
		os.Remove(dir)
		return "", fmt.Errorf("mount VirtioFS %s: %w", tag, err)
	}
	m.shares[tag] = writable
	return dir, nil
}

func (m *linuxMachine) prepare(ctx context.Context, p *guest.Prepare) error {
	dir, err := m.share(p.Tag, false)
	if err != nil {
		return err
	}
	if err := image.Apply(ctx, dir, bootstrap.Storage, p.Layers); err != nil {
		return err
	}
	if _, err := container.Sandbox(bootstrap.Storage, "sandbox"); err != nil {
		return err
	}
	return m.unmountStorage()
}

func (m *linuxMachine) unmountStorage() error {
	if !m.mounted {
		return nil
	}
	f, err := os.Open(bootstrap.Storage)
	if err != nil {
		return err
	}
	if err := errors.Join(unix.Syncfs(int(f.Fd())), f.Close()); err != nil {
		return err
	}
	if err := unix.Unmount(bootstrap.Storage, 0); err != nil {
		return err
	}
	m.mounted = false
	return nil
}

func lower(digest string) string { return "/run/images/" + digest[7:] }

func (m *linuxMachine) mountImage(p *guest.MountImage) error {
	dir, err := m.share(p.Tag, false)
	if err != nil {
		return err
	}
	f, err := image.Open(dir, p.ManifestDigest, ".ext4")
	if err != nil {
		return err
	}
	defer f.Close()
	ctrl, err := unix.Open("/dev/loop-control", unix.O_RDWR|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer unix.Close(ctrl)
	num, err := unix.IoctlRetInt(ctrl, unix.LOOP_CTL_GET_FREE)
	if err != nil {
		return err
	}
	device := fmt.Sprintf("/dev/loop%d", num)
	loop, err := unix.Open(device, unix.O_RDWR|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return err
	}
	defer unix.Close(loop)
	cfg := &unix.LoopConfig{
		Fd:   uint32(f.Fd()),
		Info: unix.LoopInfo64{Flags: unix.LO_FLAGS_READ_ONLY | unix.LO_FLAGS_AUTOCLEAR},
	}
	if err := unix.IoctlLoopConfigure(loop, cfg); err != nil {
		return err
	}
	ro, err := bootstrap.Read(fmt.Sprintf("/sys/block/loop%d/ro", num))
	if err != nil || ro != "1" {
		return errors.New("loop device is not read-only")
	}
	root := lower(p.ManifestDigest)
	if err := os.Mkdir(root, 0700); err != nil {
		return err
	}
	if err := unix.Mount(device, root, "ext4", unix.MS_RDONLY|unix.MS_NODEV|unix.MS_NOSUID, "noload"); err != nil {
		os.Remove(root)
		return err
	}
	m.roots = append(m.roots, root)
	return nil
}

func (m *linuxMachine) listeners() ([]uint32, error) {
	var ports []uint32
	for i, path := range []string{"/proc/net/tcp", "/proc/net/tcp6"} {
		text, err := bootstrap.Read(path)
		if i == 1 && errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		observed, err := tcpListeners(text)
		if err != nil {
			return nil, err
		}
		ports = append(ports, observed...)
	}
	return ports, nil
}

func (m *linuxMachine) shutdown() error {
	if m.worker != nil {
		if err := m.worker.stop(); err != nil {
			return err
		}
	}
	for _, root := range m.roots {
		if err := unix.Unmount(root, 0); err != nil {
			return err
		}
	}
	for tag := range m.shares {
		if err := unix.Unmount("/run/shares/"+tag, 0); err != nil {
			return err
		}
	}
	return m.unmountStorage()
}
