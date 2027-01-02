package config

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"

	"golang.org/x/sys/unix"
)

type Decision int

const (
	Cancel Decision = iota
	Approve
	Restrict
	// ApproveDefaults explicitly accepts the grants shown with initial trust.
	ApproveDefaults
)

type Review struct {
	Path    string
	Initial bool
	Grants  []Grant
}

type Decide func(Review) (Decision, error)

var denied = errors.New("project access was not approved")

func (d Decide) ask(r Review) (Decision, error) {
	if d == nil {
		return Cancel, denied
	}
	choice, err := d(r)
	if err != nil {
		return Cancel, err
	}
	if choice == Approve || r.Initial && (choice == Restrict || choice == ApproveDefaults && len(r.Grants) > 0) {
		return choice, nil
	}
	return Cancel, denied
}

type record struct {
	Project   Project
	Epoch     string
	Trusted   bool
	Grants    map[string]bool
	directory Identity
}

func (r record) matches(other record) bool {
	return r.Epoch == other.Epoch && r.directory == other.directory
}

// Only hold the lock for record IO. A revoke invalidates even a pending first approval.
func (p Project) withTrust(fn func(int, record) error) error {
	if !skillName.MatchString(p.WorkspaceID) || strings.Contains(p.WorkspaceID, "..") {
		return errors.New("invalid workspace ID")
	}
	if err := p.verify(); err != nil {
		return err
	}
	fd, st, err := directory(p.Home, true)
	if err != nil {
		return err
	}
	defer unix.Close(fd)
	dir := p.Home
	for _, component := range []string{".sbx", "state", "trust"} {
		dir = filepath.Join(dir, component)
		fd, st, err = privateChild(fd, dir, false)
		if err != nil {
			return err
		}
		defer unix.Close(fd)
		if component != ".sbx" && st.Mode&0777 != 0700 {
			return errors.New("state and trust directories must have mode 0700")
		}
	}
	if err := unix.Flock(fd, unix.LOCK_EX); err != nil {
		return err
	}
	if !canonical(fd, dir) {
		return changed
	}
	r := record{directory: id(st)}
	data, st, err := readFileAt(fd, p.WorkspaceID+".json", 1<<20, true)
	if err != unix.ENOENT {
		if err != nil || st.Mode&0777 != 0600 || json.Unmarshal(data, &r) != nil || r.Project != p || r.Epoch == "" || r.Trusted && r.Grants == nil {
			return errors.New("cannot verify the private project trust record")
		}
		encoded, err := json.Marshal(r)
		if err != nil || !bytes.Equal(encoded, data) {
			return errors.New("invalid project trust record")
		}
	}
	if err := fn(fd, r); err != nil {
		return err
	}
	if !canonical(fd, dir) {
		return changed
	}
	return nil
}

func writeRecord(dir int, name string, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	if len(data) > 1<<20 {
		return errors.New("access record too large")
	}
	temp := ".pending-" + rand.Text()
	fd, err := unix.Openat(dir, temp, unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_CLOEXEC, 0600)
	if err != nil {
		return err
	}
	f := os.NewFile(uintptr(fd), temp)
	defer unix.Unlinkat(dir, temp, 0)
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err := unix.Renameat(dir, temp, dir, name); err != nil {
		return err
	}
	return unix.Fsync(dir)
}

func (p Project) Revoke() error {
	return p.withTrust(func(fd int, _ record) error {
		return writeRecord(fd, p.WorkspaceID+".json", record{Project: p, Epoch: rand.Text()})
	})
}

// Snapshot names and versions without parsing project inputs before consent.
func (p Project) preview(o Options) (inputSnapshot, error) {
	var snapshot inputSnapshot
	for _, root := range []string{p.Home, p.Path} {
		dir, info, err := directory(root+"/.sbx", root == p.Home)
		if err == unix.ENOENT {
			continue
		}
		if err != nil {
			return snapshot, changed
		}
		defer unix.Close(dir)
		if root == p.Home {
			snapshot.globalDir = id(info)
		} else {
			snapshot.projectDir = id(info)
		}
		for _, name := range []string{"config.yaml", "Containerfile"} {
			if name == "Containerfile" && (root == p.Home || o.Image != "" || o.NoConfig && !o.Build) {
				continue
			}
			if name == "config.yaml" && (o.NoConfig || root == p.Path && o.Build) {
				continue
			}
			file, err := entry(dir, name)
			if err == unix.ENOENT {
				continue
			}
			if err != nil {
				return snapshot, changed
			}
			file.Atim = unix.Timespec{}
			switch {
			case root == p.Home:
				snapshot.globalFile = file
			case name == "config.yaml":
				snapshot.projectFile = file
			default:
				snapshot.recipe = file
			}
		}
	}
	return snapshot, nil
}

func (s inputSnapshot) defaultGrants(o Options) []Grant {
	if o.NoConfig || o.Build || len(o.Forward) > 0 || len(o.Reverse) > 0 ||
		s.globalFile != (unix.Stat_t{}) || s.projectFile != (unix.Stat_t{}) || s.recipe != (unix.Stat_t{}) {
		return nil
	}
	// Keep this list independent of settings so new defaults require their own review.
	return []Grant{{Kind: "host-cas"}, {Kind: "git"}, {Kind: "allow", Name: "*"}}
}

func (p Project) Resolve(o Options, decide Decide) (*Plan, error) {
	if o.Build && o.Image != "" {
		return p.capture(o, false)
	}
	var saved record
	if err := p.withTrust(func(_ int, r record) error { saved = r; return nil }); err != nil {
		return nil, err
	}
	var reviewed inputSnapshot
	var approvedDefaults []Grant
	if !saved.Trusted {
		before, err := p.preview(o)
		if err != nil {
			return nil, err
		}
		review := Review{Path: p.Path, Initial: true, Grants: before.defaultGrants(o)}
		choice, err := decide.ask(review)
		if err != nil {
			return nil, err
		}
		if choice == Restrict {
			if o.Build || len(o.Reverse) > 0 || len(o.Forward) > 0 {
				return nil, denied
			}
			return p.capture(o, true)
		}
		if choice == ApproveDefaults {
			reviewed, approvedDefaults = before, review.Grants
		}
		after, err := p.preview(o)
		if err != nil || before != after {
			return nil, changed
		}
		if err = p.withTrust(func(_ int, current record) error {
			if !current.matches(saved) {
				return changed
			}
			return nil
		}); err != nil {
			return nil, err
		}
	}
	c, err := p.capture(o, false)
	if err != nil {
		return nil, err
	}
	c.trust = saved
	grants := c.requested()
	if approvedDefaults != nil {
		if reviewed != c.inputSnapshot || !reflect.DeepEqual(grants, approvedDefaults) ||
			!reflect.DeepEqual(grants, reviewed.defaultGrants(o)) {
			return nil, changed
		}
		if err := c.recheckInputs(); err != nil {
			return nil, err
		}
		err = c.saveGrants(grants, nil)
	} else {
		err = c.approve(grants, decide, func([]Grant) error { return c.recheckInputs() })
	}
	if err != nil {
		return nil, err
	}
	if err = c.Recheck(); err != nil {
		return nil, err
	}
	return c, nil
}

// SameTrust compares the project trust lifetime and mode of two resolved launches.
// Callers must still compare effective permissions and recheck the current plan and access.
func (p *Plan) SameTrust(other *Plan) bool {
	if p == nil || other == nil || p.options.Build || other.options.Build {
		return false
	}
	if p.project.WorkspaceID == "" || p.project != other.project ||
		p.Restricted != other.Restricted || p.options.NoConfig != other.options.NoConfig {
		return false
	}
	return p.Restricted || p.trust.Trusted && other.trust.Trusted && p.trust.matches(other.trust)
}

func (c *Plan) recheckInputs() error {
	current, err := c.project.capture(c.options, c.Restricted)
	if err != nil {
		return err
	}
	if c.globalDir != current.globalDir || c.projectDir != current.projectDir ||
		!unchanged(c.globalFile, current.globalFile) || !unchanged(c.projectFile, current.projectFile) ||
		!unchanged(c.recipe, current.recipe) {
		return changed
	}
	return nil
}

func (c *Plan) Recheck() error {
	return c.recheck(nil)
}

func (c *Plan) recheck(access []Grant) error {
	if err := c.recheckInputs(); err != nil {
		return err
	}
	if c.Restricted || c.options.Build && c.options.Image != "" {
		return nil
	}
	return c.project.withTrust(func(_ int, r record) error {
		if !r.Trusted || !r.matches(c.trust) || !r.covers(c.requested()) || !r.covers(access) {
			return denied
		}
		return nil
	})
}
