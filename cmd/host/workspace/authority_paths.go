package workspace

import (
	"errors"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"syscall"

	"sbx/cmd/host/config"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

type installation struct {
	dir string
	ids map[string]storage.FileID
}

// dir is the physical directory of the running Host executable.
func inspectInstallation(dir string) (installation, error) {
	if !filepath.IsAbs(dir) || filepath.Clean(dir) != dir {
		return installation{}, errors.New("expected a physical installation directory")
	}
	i := installation{dir: dir, ids: make(map[string]storage.FileID)}
	for _, name := range []string{".", "system", "sbx", "sbx-host", "system/kernel", "system/runtime.ext4", "system/builder.ext4"} {
		info, err := os.Lstat(filepath.Join(dir, name))
		if err != nil {
			return installation{}, err
		}
		if name == "." || name == "system" {
			if !info.IsDir() {
				return installation{}, errors.New("expected a real installation directory")
			}
		} else if !info.Mode().IsRegular() || info.Sys().(*syscall.Stat_t).Nlink != 1 {
			return installation{}, errors.New("installed files must be regular files without links")
		}
		i.ids[name] = storage.Identity(info)
	}
	return i, nil
}

func rejectAncestor(path string, id storage.FileID) error {
	for ; ; path = filepath.Dir(path) {
		info, err := os.Lstat(path)
		if err != nil {
			return err
		}
		if info.Mode()&os.ModeSymlink != 0 || storage.Identity(info) == id {
			return state.ErrOverlap
		}
		if path == "/" {
			return nil
		}
	}
}

// Protect both private socket directory formats even before host.sock is bound.
var controlDirectory = regexp.MustCompile(`^sbx-(management-[0-9]+|[0-9a-f]{32})$`)

func (i installation) checkSource(path string, id storage.FileID, writable bool) error {
	if !filepath.IsAbs(path) {
		return errors.New("expected an absolute Host path")
	}
	info, err := os.Lstat(path)
	if err != nil || storage.Identity(info) != id || !info.IsDir() && !info.Mode().IsRegular() {
		return errors.New("cannot verify the selected Host file or directory")
	}
	if err := rejectAncestor("/private/tmp", id); err != nil {
		return err
	}
	if controlDirectory.MatchString(filepath.Base(path)) {
		parent, err := os.Stat(filepath.Dir(path))
		if err != nil {
			return err
		}
		tmp, err := os.Stat("/private/tmp")
		if err != nil || os.SameFile(parent, tmp) {
			return state.ErrOverlap
		}
	}
	if !writable {
		return nil
	}
	if err := rejectAncestor(i.dir, id); err != nil {
		return err
	}
	return rejectAncestor(path, i.ids["."])
}

func (i installation) preflight(w state.Workspace, mounts []config.Grant) error {
	current, err := inspectInstallation(i.dir)
	if err != nil || !maps.Equal(i.ids, current.ids) {
		return errors.New("cannot verify the sbx installation; check the installed files before launching")
	}
	if err := i.checkSource(w.Path, w.Directory, true); err != nil {
		return err
	}
	for _, grant := range mounts {
		if err := i.checkSource(grant.Source.Path, storage.FileID(grant.Source.Identity), grant.Writable); err != nil {
			return err
		}
	}
	return nil
}
