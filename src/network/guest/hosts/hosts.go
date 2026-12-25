package hosts

import (
	"bufio"
	"errors"
	"io"
	"os"
	"strings"

	"network/link"

	"golang.org/x/sys/unix"
)

func Setup(args []string, etc string, output io.Writer) error {
	if len(args) == 0 {
		return nil
	}
	if len(args) != 1 || args[0] != "--reverse" {
		return errors.New("unexpected guest argument")
	}
	if err := prepareHosts(etc); err != nil {
		return err
	}
	_, err := io.WriteString(output, link.HostsReady)
	return err
}

// The helper runs as root before dropping privileges. Neither /etc nor
// hosts may redirect the write or be controlled by the sandbox user.
func openHosts(etc string) (*os.File, error) {
	dir, err := unix.Open(etc, unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	defer unix.Close(dir)
	var parent, entry unix.Stat_t
	if err := unix.Fstat(dir, &parent); err != nil {
		return nil, err
	}
	if int(parent.Uid) != os.Geteuid() || parent.Mode&022 != 0 || parent.Mode&0001 == 0 {
		return nil, errors.New("unsafe /etc directory")
	}
	const flags = unix.O_RDWR | unix.O_APPEND | unix.O_NOFOLLOW | unix.O_CLOEXEC | unix.O_NONBLOCK
	err = unix.Fstatat(dir, "hosts", &entry, unix.AT_SYMLINK_NOFOLLOW)
	if err == unix.ENOENT {
		fd, err := unix.Openat(dir, "hosts", flags|unix.O_CREAT|unix.O_EXCL, 0644)
		if err != nil {
			return nil, err
		}
		// The bootstrap runs with umask 077; the sandbox must be able to read this file.
		if err := unix.Fchmod(fd, 0644); err != nil {
			unix.Close(fd)
			return nil, err
		}
		return os.NewFile(uintptr(fd), "hosts"), nil
	}
	if err != nil {
		return nil, err
	}
	if entry.Mode&unix.S_IFMT != unix.S_IFREG || entry.Nlink != 1 || int(entry.Uid) != os.Geteuid() ||
		entry.Mode&022 != 0 || entry.Mode&0004 == 0 {
		return nil, errors.New("unsafe /etc/hosts")
	}
	fd, err := unix.Openat(dir, "hosts", flags, 0)
	if err != nil {
		return nil, err
	}
	var opened unix.Stat_t
	if err := unix.Fstat(fd, &opened); err != nil || entry.Dev != opened.Dev || entry.Ino != opened.Ino {
		unix.Close(fd)
		return nil, errors.New("cannot verify /etc/hosts identity")
	}
	return os.NewFile(uintptr(fd), "hosts"), nil
}

func prepareHosts(etc string) error {
	hosts, err := openHosts(etc)
	if err != nil {
		return err
	}
	defer hosts.Close()
	gateway := link.GatewayIP.String()
	hasMapping := false
	lines := bufio.NewScanner(hosts)
	for lines.Scan() {
		line, _, _ := strings.Cut(lines.Text(), "#")
		fields := strings.Fields(line)
		for i, name := range fields {
			if i == 0 || !strings.EqualFold(strings.TrimSuffix(name, "."), "host.sbx") {
				continue
			}
			if fields[0] != gateway {
				return errors.New("conflicting host.sbx address")
			}
			hasMapping = hasMapping || strings.EqualFold(name, "host.sbx")
		}
	}
	if lines.Err() != nil || hasMapping {
		return lines.Err()
	}
	_, err = hosts.WriteString("\n" + gateway + " host.sbx\n")
	return err
}
