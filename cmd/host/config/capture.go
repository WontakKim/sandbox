package config

import (
	"errors"
	"fmt"
	"path/filepath"

	"golang.org/x/sys/unix"
)

// Project uses the canonical directory and identity selected by Host lifecycle admission.
type Project struct {
	Home, Path, WorkspaceID string
	Identity                Identity
}

type Plan struct {
	Image                                    string
	WorkspaceImage, Restricted, TrustHostCAs bool
	Network                                  Network
	trust                                    record
	project                                  Project
	options                                  Options
	settings                                 settings
	projectEnv                               []string
	inputSnapshot
}

type inputSnapshot struct {
	globalDir, projectDir           Identity
	globalFile, projectFile, recipe unix.Stat_t
}

func (p Project) verify() error {
	home, _, err := directory(p.Home, true)
	if err != nil {
		return errors.New("expected a canonical HOME owned by you without group or other write access")
	}
	unix.Close(home)
	fd, st, err := directory(p.Path, false)
	if err != nil {
		return errors.New("cannot verify the project directory")
	}
	unix.Close(fd)
	if id(st) != p.Identity || overlaps(p.Path, filepath.Join(p.Home, ".sbx")) {
		return errors.New("project changed or overlaps Host storage")
	}
	return nil
}

func readSettings(dir int, global bool) (settings, unix.Stat_t, error) {
	data, st, err := readFileAt(dir, "config.yaml", maxConfigBytes, global)
	if err == unix.ENOENT {
		return settings{}, unix.Stat_t{}, nil
	}
	if err != nil {
		return settings{}, st, err
	}
	s, err := parse(data)
	if err != nil {
		return settings{}, st, err
	}
	if current, err := entry(dir, "config.yaml"); err != nil || !unchanged(st, current) {
		return settings{}, st, changed
	}
	return s, st, nil
}

func enabled(value *bool, fallback bool) bool {
	if value != nil {
		return *value
	}
	return fallback
}

func (p Project) capture(o Options, restricted bool) (*Plan, error) {
	named := o.Build && o.Image != ""
	if named {
		if !validImage(o.Image) {
			return nil, errors.New("invalid image name")
		}
		home, _, err := directory(p.Home, true)
		if err != nil {
			return nil, errors.New("cannot verify HOME")
		}
		unix.Close(home)
	} else if err := p.verify(); err != nil {
		return nil, err
	}
	c := &Plan{project: p, options: o, Restricted: restricted}
	configured := !restricted && !o.NoConfig
	var global, local settings
	if configured {
		dir, info, err := directory(p.Home+"/.sbx", true)
		if err != nil && err != unix.ENOENT {
			return nil, errors.New("cannot verify ~/.sbx")
		}
		if err == nil {
			defer unix.Close(dir)
			c.globalDir = id(info)
			global, c.globalFile, err = readSettings(dir, true)
			if err != nil {
				return nil, fmt.Errorf("~/.sbx/config.yaml: %w", err)
			}
		}
	}
	if named {
		c.Image = o.Image
		c.TrustHostCAs = configured && enabled(global.TrustHostCAs, true)
		return c, nil
	}
	dir, info, err := directory(p.Path+"/.sbx", false)
	if err != nil && err != unix.ENOENT {
		return nil, errors.New("project .sbx must be a real directory")
	}
	if err == nil {
		defer unix.Close(dir)
		c.projectDir = id(info)
		if configured && !o.Build {
			local, c.projectFile, err = readSettings(dir, false)
			if err != nil {
				return nil, fmt.Errorf(".sbx/config.yaml: %w", err)
			}
		}
		if o.Image == "" && (configured || o.Build) && !restricted {
			file, err := entry(dir, "Containerfile")
			if err != nil && err != unix.ENOENT {
				return nil, errors.New("cannot check .sbx/Containerfile")
			}
			if err == nil {
				if file.Mode&unix.S_IFMT != unix.S_IFREG || file.Nlink != 1 {
					return nil, errors.New("expected a regular .sbx/Containerfile without links")
				}
				c.recipe = file
				c.WorkspaceImage = true
			}
		}
	}
	if o.Build && o.Image == "" && !c.WorkspaceImage {
		return nil, errors.New("building a workspace image requires a trusted project with .sbx/Containerfile")
	}
	s, err := merge(global, local, o)
	if err != nil {
		return nil, err
	}
	c.settings = s
	c.projectEnv = local.Env
	c.Network = s.Network
	c.TrustHostCAs = configured && enabled(s.TrustHostCAs, true)
	if !c.WorkspaceImage {
		c.Image = s.DefaultImage
	}
	if err := p.verify(); err != nil {
		return nil, err
	}
	for name, want := range map[string]Identity{p.Home: c.globalDir, p.Path: c.projectDir} {
		if want == (Identity{}) {
			continue
		}
		var st unix.Stat_t
		if unix.Lstat(name+"/.sbx", &st) != nil || id(st) != want {
			return nil, changed
		}
	}
	return c, nil
}
