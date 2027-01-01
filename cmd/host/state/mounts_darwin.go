package state

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode/utf8"

	"sbx/cmd/host/storage"
)

var ErrOverlap = errors.New("mount overlaps a protected or writable Host path")

// Path is the absolute source as approved, before resolving symbolic links.
// Additional is true only for explicit share entries, never built-in grants.
type Mount struct {
	Path       string
	Writable   bool
	Additional bool
}

type claim struct {
	Mount
	ID          storage.FileID
	Route       []storage.FileID
	IsDirectory bool
}

// Both the resolved target and directories containing links used to approve
// it must be protected against a writer in a different workspace.
func capture(m Mount) (claim, error) {
	if !filepath.IsAbs(m.Path) || !utf8.ValidString(m.Path) {
		return claim{}, errors.New("expected an absolute Host path")
	}
	info, err := os.Stat(m.Path)
	if err != nil {
		return claim{}, err
	}
	c := claim{Mount: m, ID: storage.Identity(info), IsDirectory: info.IsDir()}
	current := "/"
	parts := strings.Split(m.Path, "/")
	for links := 0; len(parts) > 0; {
		part := parts[0]
		parts = parts[1:]
		path := filepath.Join(current, part)
		entry, err := os.Lstat(path)
		if err != nil {
			return claim{}, err
		}
		c.Route = append(c.Route, storage.Identity(entry))
		if entry.Mode()&os.ModeSymlink == 0 {
			current = path
			continue
		}
		links++
		if links > 40 {
			return claim{}, errors.New("too many mount path links")
		}
		link, err := os.Readlink(path)
		if err != nil {
			return claim{}, err
		}
		if filepath.IsAbs(link) {
			current = "/"
		}
		parts = append(strings.Split(link, "/"), parts...)
	}
	if c.ID != c.Route[len(c.Route)-1] {
		return claim{}, errors.New("mount source changed")
	}
	return c, nil
}

func (c claim) conflicts(other claim) bool {
	if c.Additional && other.Additional && c.IsDirectory && other.IsDirectory && c.ID == other.ID {
		return false
	}
	return (c.Writable || other.Writable) && (slices.Contains(c.Route, other.ID) || slices.Contains(other.Route, c.ID))
}

func (r Record) claims() ([]claim, error) {
	project, err := capture(Mount{Path: r.Workspace.Path, Writable: true})
	if err != nil || project.ID != r.Workspace.Directory {
		return nil, errors.New("active project directory changed")
	}
	for _, saved := range r.Mounts {
		current, err := capture(saved.Mount)
		if err != nil || current.ID != saved.ID || current.IsDirectory != saved.IsDirectory || !slices.Equal(current.Route, saved.Route) {
			return nil, errors.New("active mount source changed")
		}
	}
	claims := append([]claim{project}, r.Mounts...)
	if filepath.Dir(filepath.Dir(r.Socket)) == "/private/tmp" {
		control, err := capture(Mount{Path: filepath.Dir(r.Socket), Writable: true})
		if err != nil || control.ID != r.SocketDir {
			return nil, ErrRecovery
		}
		for _, c := range claims {
			if c.conflicts(control) {
				return nil, ErrOverlap
			}
		}
		claims = append(claims, control)
	}
	return claims, nil
}

func (s *Store) checkClaims(next Record, rows []Record) error {
	root, err := capture(Mount{Path: s.root, Writable: true})
	if err != nil {
		return err
	}
	requested, err := next.claims()
	if err != nil {
		return err
	}
	for _, c := range requested {
		if c.conflicts(root) {
			return ErrOverlap
		}
	}
	for _, row := range rows {
		if row.RunID == next.RunID {
			continue
		}
		active, err := row.claims()
		if err != nil {
			return err
		}
		for _, c := range requested {
			for _, peer := range active {
				if c.conflicts(peer) {
					return ErrOverlap
				}
			}
		}
	}
	return nil
}

// AddMounts reserves approved sources for the rest of this run. Call it before
// exposing any source to the VM. An empty call rechecks existing reservations.
func (o *Owner) AddMounts(ctx context.Context, mounts ...Mount) error {
	return o.update(ctx, func(r *Record) error {
		rows, err := o.store.inventory()
		if err != nil {
			return err
		}
		for _, mount := range mounts {
			if slices.ContainsFunc(r.Mounts, func(c claim) bool { return c.Mount == mount }) {
				continue
			}
			c, err := capture(mount)
			if err != nil {
				return err
			}
			r.Mounts = append(r.Mounts, c)
		}
		return o.store.checkClaims(*r, rows)
	})
}
