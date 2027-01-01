// Package vm owns a single Virtualization.framework machine and its transports.
package vm

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"syscall"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/guest"
)

func (c Config) system() (string, string, error) {
	if !filepath.IsAbs(c.SystemDir) {
		return "", "", errors.New("system image directory must be absolute")
	}
	kernel := filepath.Join(c.SystemDir, "kernel")
	name := "runtime.ext4"
	if c.Mode == guest.Mode_BUILDER {
		name = "builder.ext4"
	}
	root := filepath.Join(c.SystemDir, name)
	// Linux arm64 Image magic and the ext4 superblock signature. The system
	// assembler verifies content digests before installing these read-only files.
	if err := checkSystem(kernel, 56, "ARMd"); err != nil {
		return "", "", err
	}
	if err := checkSystem(root, 1080, "\x53\xef"); err != nil {
		return "", "", err
	}
	return kernel, root, nil
}

func checkSystem(path string, offset int64, magic string) error {
	f, err := os.OpenFile(path, unix.O_NOFOLLOW_ANY|unix.O_NONBLOCK, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	owner := info.Sys().(*syscall.Stat_t).Uid
	if info.Mode() != 0444 || owner != 0 && owner != uint32(os.Geteuid()) {
		return fmt.Errorf("expected a read-only system file owned by you or root: %s", path)
	}
	b := make([]byte, len(magic))
	if _, err = f.ReadAt(b, offset); err != nil {
		return err
	}
	if string(b) != magic {
		return fmt.Errorf("invalid system file format: %s", path)
	}
	return nil
}

func imageDirectory(r state.Record) (string, error) {
	path := filepath.Join(filepath.Dir(r.Disk.Path), "images")
	dir, err := storage.PrivateDirectory(path)
	if err != nil {
		return "", err
	}
	defer dir.Close()
	info, err := dir.Stat()
	if err != nil {
		return "", err
	}
	if storage.Identity(info) != r.ImageDir {
		return "", state.ErrRecovery
	}
	names, err := dir.Readdirnames(-1)
	if err != nil {
		return "", err
	}
	known := make(map[string]storage.Disk, len(r.Images))
	for _, d := range r.Images {
		known[d.Path] = d
	}
	if len(known) != len(names) {
		return "", state.ErrRecovery
	}
	for _, name := range names {
		d := known[filepath.Join(path, name)]
		if !d.ReadOnly {
			return "", state.ErrRecovery
		}
		if err := d.Check(); err != nil {
			return "", err
		}
	}
	return path, nil
}

func checkLayers(path string) error {
	dir, err := storage.PrivateDirectory(path)
	if err != nil {
		return err
	}
	defer dir.Close()
	entries, err := dir.ReadDir(-1)
	if err != nil {
		return err
	}
	digest := regexp.MustCompile(`^[a-f0-9]{64}$`)
	for _, entry := range entries {
		info, err := entry.Info()
		if err != nil {
			return err
		}
		st := info.Sys().(*syscall.Stat_t)
		if !digest.MatchString(entry.Name()) || (info.Mode() != 0600 && info.Mode() != 0400) || st.Nlink != 1 || st.Uid != uint32(os.Geteuid()) {
			return errors.New("expected a private directory of approved layer files")
		}
	}
	return nil
}

type Config struct {
	SystemDir string
	Console   *os.File // Optional private diagnostic file, borrowed only during Start.
	Mode      guest.Mode
	RunID     string
	Disk      storage.Disk
	Kind      guest.Disk_Kind
	Workspace *state.Record
	Policy    *network.Policy
	Layers    string
}

var validRun = regexp.MustCompile(`^[a-f0-9]{32}$`)

func (c Config) validate() error {
	if !validRun.MatchString(c.RunID) || c.Disk.ReadOnly || c.Kind != guest.Disk_NEW && !(c.Mode == guest.Mode_PREPARATION && c.Kind == guest.Disk_PARENT) {
		return errors.New("invalid run or working disk")
	}
	if c.Console != nil {
		info, err := c.Console.Stat()
		if err != nil {
			return err
		}
		st := info.Sys().(*syscall.Stat_t)
		if info.Mode() != 0600 || st.Uid != uint32(os.Geteuid()) || st.Nlink != 1 || storage.Identity(info) == c.Disk.ID {
			return errors.New("expected a private diagnostic file")
		}
	}
	switch c.Mode {
	case guest.Mode_RUNTIME:
		if c.Workspace == nil || c.Workspace.Removing || c.Workspace.BootID != "" ||
			c.Workspace.RunID != c.RunID || c.Workspace.Disk != c.Disk || c.Policy == nil || c.Layers != "" {
			return errors.New("runtime requires the owning workspace and its network policy")
		}
	case guest.Mode_PREPARATION:
		if c.Workspace != nil || c.Policy != nil || c.Layers == "" {
			return errors.New("preparation requires private layers without workspace access or networking")
		}
	case guest.Mode_BUILDER:
		if c.Workspace != nil || c.Policy != nil || c.Layers != "" {
			return errors.New("builder cannot inherit shares or a workspace network")
		}
	default:
		return errors.New("unknown machine role")
	}
	return nil
}
