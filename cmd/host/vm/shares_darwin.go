package vm

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/Code-Hex/vz/v4"
	"golang.org/x/sys/unix"

	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/guest"
)

const (
	writableTag = "approved-rw"
	readOnlyTag = "approved-ro"
)

// Replacing a VZSharedDirectory even with one pointing to the same path
// can invalidate existing Guest bind mounts. Keep the original object.
type grant struct {
	path string
	dir  *vz.SharedDirectory
}

func (m *Machine) runtimeShares(cfg *vz.VirtualMachineConfiguration, r state.Record) error {
	path, err := imageDirectory(r)
	if err != nil {
		return err
	}
	images, err := readOnlyShare(ImagesTag, path)
	if err != nil {
		return err
	}
	devices := []vz.DirectorySharingDeviceConfiguration{images}
	m.grants = make(map[string][]grant)
	// Guest mounts one tag with one access mode for its entire lifetime.
	for _, tag := range []string{readOnlyTag, writableTag} {
		dev, err := vz.NewVirtioFileSystemDeviceConfiguration(tag)
		if err != nil {
			return err
		}
		empty, err := vz.NewMultipleDirectoryShare(nil)
		if err != nil {
			return err
		}
		dev.SetDirectoryShare(empty)
		devices = append(devices, dev)
	}
	cfg.SetDirectorySharingDevicesVirtualMachineConfiguration(devices)
	return nil
}

func checkGrant(r state.Record, path string, writable bool) error {
	if !filepath.IsAbs(path) || filepath.Clean(path) != path {
		return errors.New("expected a physical directory path")
	}
	f, err := os.OpenFile(path, unix.O_NOFOLLOW_ANY|unix.O_DIRECTORY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	id := storage.Identity(info)
	if writable && r.Workspace.Path == path && r.Workspace.Directory == id {
		return nil
	}
	for _, grant := range r.Mounts {
		if grant.Path == path && grant.IsDirectory && grant.ID == id && grant.Writable == writable {
			return nil
		}
	}
	return errors.New("directory is not reserved with this access")
}

// Share publishes one approved physical directory and returns the Guest tag
// and relative path. Recheck approval and reserve this route before each call.
func (m *Machine) Share(r state.Record, path string, writable bool) (string, string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.mode != guest.Mode_RUNTIME || m.lifetime.Err() != nil || r.Removing || r.Disk != m.disk || r.RunID != m.Identity.RunId || r.BootID != m.Identity.BootId {
		return "", "", errors.New("expected the active workspace boot")
	}
	tag := readOnlyTag
	if writable {
		tag = writableTag
	}
	if err := checkGrant(r, path, writable); err != nil {
		return "", "", err
	}
	previous := m.grants[tag]
	entries := make(map[string]*vz.SharedDirectory, len(previous)+1)
	for i, g := range previous {
		name := fmt.Sprintf("mount-%d", i)
		if g.path == path {
			return tag, name, nil
		}
		if err := checkGrant(r, g.path, writable); err != nil {
			return "", "", err
		}
		entries[name] = g.dir
	}
	name := fmt.Sprintf("mount-%d", len(previous))
	dir, err := vz.NewSharedDirectory(path, !writable)
	if err != nil {
		return "", "", err
	}
	entries[name] = dir
	share, err := vz.NewMultipleDirectoryShare(entries)
	if err != nil {
		return "", "", err
	}
	for _, device := range m.v.DirectorySharingDevices() {
		d, ok := device.(*vz.VirtioFileSystemDevice)
		if !ok || d.Tag() != tag {
			continue
		}
		if err := d.SetDirectoryShare(share); err != nil {
			return "", "", err
		}
		m.grants[tag] = append(previous, grant{path, dir})
		for _, g := range m.grants[tag] {
			if err := checkGrant(r, g.path, writable); err != nil {
				m.finish(err)
				return "", "", err
			}
		}
		return tag, name, nil
	}
	return "", "", errors.New("missing directory sharing device")
}
