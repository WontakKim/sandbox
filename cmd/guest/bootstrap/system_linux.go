package bootstrap

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"strconv"
	"strings"

	"github.com/vishvananda/netlink"
	"golang.org/x/sys/unix"

	"sbx/proto/guest"
)

func Read(path string) (string, error) {
	b, err := os.ReadFile(path)
	return strings.TrimSpace(string(b)), err
}

func System() (guest.Mode, string, string, error) {
	if err := mountSystem(); err != nil {
		return 0, "", "", err
	}
	line, err := Read("/proc/cmdline")
	if err != nil {
		return 0, "", "", err
	}
	mode, run, err := Identity(line)
	if err != nil {
		return 0, "", "", err
	}
	boot, err := Read("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return 0, "", "", err
	}
	lo, err := netlink.LinkByName("lo")
	if err != nil {
		return 0, "", "", err
	}
	if err := netlink.LinkSetUp(lo); err != nil {
		return 0, "", "", err
	}
	if mode == guest.Mode_RUNTIME {
		// Orphaned detached runc children become directly waitable, including the
		// original wait status (runc's numeric exit alone cannot identify signals).
		if err := unix.Prctl(unix.PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0); err != nil {
			return 0, "", "", err
		}
	}
	return mode, run, boot, nil
}

func mountSystem() error {
	if err := unix.Mount("", "/", "", unix.MS_REC|unix.MS_PRIVATE, ""); err != nil {
		return err
	}
	for _, m := range []struct{ path, kind, options string }{
		{"/proc", "proc", ""},
		{"/sys", "sysfs", ""},
		{"/run", "tmpfs", "mode=0755"},
		{"/tmp", "tmpfs", "mode=1777"},
		{"/dev/pts", "devpts", "ptmxmode=0666,mode=0620"},
		{"/sys/fs/cgroup", "cgroup2", ""},
	} {
		if err := os.MkdirAll(m.path, 0755); err != nil {
			return err
		}
		if err := unix.Mount(m.kind, m.path, m.kind, unix.MS_NOSUID, m.options); err != nil {
			return fmt.Errorf("mount %s: %w", m.path, err)
		}
	}
	var st unix.Statfs_t
	if err := unix.Statfs("/", &st); err != nil {
		return err
	}
	if st.Flags&unix.ST_RDONLY == 0 {
		return errors.New("system root must be read-only")
	}
	for _, dir := range []string{Storage, "/run/containers", "/run/images", "/run/shares"} {
		if err := os.Mkdir(dir, 0700); err != nil {
			return err
		}
	}
	return nil
}

func Configure(ctx context.Context, mode guest.Mode, r *guest.Configure) error {
	if mode != guest.Mode_PREPARATION {
		link, err := Network(mode, r.Network)
		if err != nil {
			return err
		}
		if err := link.configure(); err != nil {
			return fmt.Errorf("configure network: %w", err)
		}
	} else if r.Network != nil {
		return errors.New("network is not permitted during preparation")
	}
	device, err := inspectDisk()
	if err != nil {
		return err
	}
	err = Initialize(mode, r.Disk, device, func(tool string, args ...string) error {
		cmd := exec.CommandContext(ctx, tool, args...)
		cmd.Stdout = os.Stderr
		cmd.Stderr = os.Stderr
		if err := cmd.Run(); err != nil {
			return fmt.Errorf("run %s: %w", tool, err)
		}
		return nil
	})
	if err != nil {
		return err
	}
	return unix.Mount(diskPath, Storage, "ext4", unix.MS_NODEV|unix.MS_NOSUID, "")
}

func inspectDisk() (Device, error) {
	var d Device
	serial, err := Read("/sys/block/vdb/serial")
	if err != nil {
		return d, err
	}
	d.Serial = serial
	sectors, err := Read("/sys/block/vdb/size")
	if err != nil {
		return d, err
	}
	n, err := strconv.ParseUint(sectors, 10, 55)
	if err != nil {
		return d, err
	}
	d.Size = n * 512
	ro, err := Read("/sys/block/vdb/ro")
	if err != nil {
		return d, err
	}
	d.ReadOnly = ro != "0"
	var st unix.Stat_t
	if err := unix.Lstat(diskPath, &st); err != nil {
		return d, err
	}
	dev, err := Read("/sys/block/vdb/dev")
	if err != nil {
		return d, err
	}
	if st.Mode&unix.S_IFMT != unix.S_IFBLK || dev != fmt.Sprintf("%d:%d", unix.Major(st.Rdev), unix.Minor(st.Rdev)) {
		return d, errors.New("wrong block device")
	}
	mounts, err := Read("/proc/self/mountinfo")
	if err != nil {
		return d, err
	}
	for line := range strings.Lines(mounts) {
		fields := strings.Fields(line)
		if len(fields) > 2 && fields[2] == dev {
			d.InUse = true
		}
	}
	f, err := os.OpenFile(diskPath, os.O_RDONLY|unix.O_EXCL|unix.O_NOFOLLOW, 0)
	if err != nil {
		return d, err
	}
	defer f.Close()
	// The serial ties the device to the request. For NEW, the Host must supply a newly created
	// disk it owns exclusively. A zeroed first MiB can't prove ownership or rule out data elsewhere.
	header := make([]byte, 1<<20)
	if _, err := io.ReadFull(f, header); err != nil {
		return d, err
	}
	d.Blank = len(bytes.Trim(header, "\x00")) == 0
	return d, nil
}

func (l Link) configure() error {
	device, err := netlink.LinkByName("eth0")
	if err != nil {
		return err
	}
	if err := netlink.LinkSetUp(device); err != nil {
		return err
	}
	address := &netlink.Addr{IPNet: &net.IPNet{IP: l.Address.Addr().AsSlice(), Mask: net.CIDRMask(l.Address.Bits(), 32)}}
	if err := netlink.AddrAdd(device, address); err != nil {
		return err
	}
	if err := netlink.RouteAdd(&netlink.Route{LinkIndex: device.Attrs().Index, Gw: l.Gateway.AsSlice()}); err != nil {
		return err
	}
	for file, data := range map[string]string{"hosts": l.Hosts, "resolv.conf": l.Resolver} {
		source := "/run/" + file
		if err := os.WriteFile(source, []byte(data), 0644); err != nil {
			return err
		}
		if err := unix.Mount(source, "/etc/"+file, "", unix.MS_BIND, ""); err != nil {
			return err
		}
	}
	return nil
}
