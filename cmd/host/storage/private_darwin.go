// Package storage manages the Host's private APFS files.
package storage

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"

	"golang.org/x/sys/unix"
)

// Init returns the physical path to the user's .sbx root.
func Init(home string) (string, error) {
	if !filepath.IsAbs(home) || strings.Contains(home+"/", "/../") {
		return "", errors.New("set HOME to an absolute directory without '..'")
	}
	home, err := filepath.EvalSymlinks(home)
	if err != nil {
		return "", err
	}
	parent, err := openDirectory(home, false)
	if err != nil {
		return "", err
	}
	defer parent.Close()
	root, err := makeDirectory(parent, ".sbx", false)
	if err != nil {
		return "", err
	}
	defer root.Close()
	for name, subdirs := range map[string][]string{
		"images": nil, "runtime": nil,
		"cache": {"prepared", "staging"},
		"state": {"locks", "operations", "trust", "workspaces"},
	} {
		dir, err := makeDirectory(root, name, true)
		if err != nil {
			return "", err
		}
		defer dir.Close()
		for _, subdir := range subdirs {
			sub, err := makeDirectory(dir, subdir, true)
			if err != nil {
				return "", err
			}
			sub.Close()
		}
	}
	return root.Name(), nil
}

func makeDirectory(parent *os.File, name string, private bool) (*os.File, error) {
	err := unix.Mkdirat(int(parent.Fd()), name, 0700)
	if err == nil {
		if err := parent.Sync(); err != nil {
			return nil, err
		}
	} else if !errors.Is(err, unix.EEXIST) {
		return nil, err
	}
	return openDirectory(filepath.Join(parent.Name(), name), private)
}

func PrivateDirectory(path string) (*os.File, error) {
	return openDirectory(path, true)
}

func OpenPrivate(path string) (*os.File, error) {
	f, err := os.OpenFile(path, unix.O_NONBLOCK|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return nil, err
	}
	if err := checkFile(f, 0600); err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

func openDirectory(path string, private bool) (*os.File, error) {
	f, err := os.OpenFile(path, unix.O_DIRECTORY|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err == nil && (info.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) || info.Mode()&0022 != 0 || private && info.Mode() != os.ModeDir|0700) {
		err = fmt.Errorf("%s must be owned by you and private", path)
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}
