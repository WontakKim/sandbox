package workspace

import (
	"context"
	"errors"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"

	"sbx/cmd/host/config"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/proto/host"
)

func cacheRow(entry image.CacheEntry) *host.CacheEntry {
	source, name, _ := strings.Cut(entry.Reference, "/")
	row := &host.CacheEntry{Source: source, Name: name, AllocatedBytes: uint64(entry.AllocatedBytes)}
	if entry.ExclusiveBytes != nil {
		row.ExclusiveBytes = new(uint64(*entry.ExclusiveBytes))
	}
	if !entry.LastUsed.IsZero() {
		row.LastUsedUnix = entry.LastUsed.Unix()
	}
	return row
}

// Inspect the recipe only when already trusted. Never ask, read settings,
// create a project directory or look up Host certificates for inventory.
func projectDefinition(home string, w state.Workspace) (*image.Definition, bool) {
	dir := filepath.Join(w.Path, ".sbx")
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() {
		return nil, !errors.Is(err, os.ErrNotExist)
	}
	if _, err := os.Lstat(filepath.Join(dir, "Containerfile")); errors.Is(err, os.ErrNotExist) {
		return nil, false
	}
	project := config.Project{Home: home, Path: w.Path, WorkspaceID: w.ID, Identity: config.Identity(w.Directory)}
	plan, err := project.Resolve(config.Options{Build: true, NoConfig: true}, nil)
	if err != nil {
		return nil, true
	}
	d, err := (&request{workspace: w, plan: plan}).captureDefinition(home)
	if err != nil || plan.Recheck() != nil {
		return nil, true
	}
	return d, false
}

func listImages(ctx context.Context, home string, store *state.Store, path string) ([]*host.Image, error) {
	root := filepath.Join(home, ".sbx")
	definitions, catalogErr := image.Catalog(root)
	var current string
	w, err := resolveWorkspace(store, path)
	unavailable := err != nil
	if err == nil {
		current = "workspace/" + w.ID
		var d *image.Definition
		d, unavailable = projectDefinition(home, w)
		if d != nil {
			definitions = append(definitions, d)
		}
	}
	var packed []image.Packed
	var cache []image.CacheEntry
	var cacheErr error
	images, packedErr := image.Open(root)
	if packedErr == nil {
		packed, packedErr = images.List(ctx)
		cache, cacheErr = images.ListCache(ctx)
	}
	rows := describeImages(definitions, packed, cache, current, unavailable)
	// Inspect has no warning field. Keep verified rows alongside an explicit
	// diagnostic rather than interpreting failed lookups as absence.
	if catalogErr != nil || packedErr != nil || cacheErr != nil {
		rows = append(rows, &host.Image{Source: "warning", Name: "inventory", Status: "incomplete; check image definitions, storage and cache permissions"})
	}
	return rows, ctx.Err()
}

func describeImages(definitions []*image.Definition, packed []image.Packed, cache []image.CacheEntry, current string, unavailable bool) []*host.Image {
	defs := make(map[string]*image.Definition)
	for _, d := range definitions {
		defs[d.Reference()] = d
	}
	published := make(map[string]image.Packed)
	for _, p := range packed {
		if strings.HasPrefix(p.Reference, "workspace/") && p.Reference != current {
			continue
		}
		published[p.Reference] = p
		if defs[p.Reference] == nil {
			defs[p.Reference] = nil
		}
	}
	prepared := make(map[string]image.CacheEntry)
	for _, entry := range cache {
		if entry.Current {
			prepared[entry.Reference] = entry
		}
	}
	if unavailable {
		defs[current] = nil
	}
	var rows []*host.Image
	for _, ref := range slices.Sorted(maps.Keys(defs)) {
		source, name, _ := strings.Cut(ref, "/")
		if ref == current {
			source, name = "workspace", "current"
		}
		row := &host.Image{Source: source, Name: name, Status: "available"}
		d := defs[ref]
		if p, ok := published[ref]; ok {
			row.PackedBytes = new(uint64(p.PackedSize))
			row.Status = "built"
			if entry, ok := prepared[ref]; ok && entry.Manifest == p.Manifest.Digest {
				row.UnpackedBytes = new(uint64(entry.LogicalBytes))
				row.Status = "ready"
			}
			if d != nil && (p.Parent != d.Parent() || p.ParentDigest != published[d.Parent()].Manifest.Digest || p.InputDigest != d.InputDigest(p.ParentDigest)) {
				row.Status = "outdated"
			}
		}
		if ref == current && d == nil {
			row.Status = "unavailable; check project trust and .sbx/Containerfile"
		}
		rows = append(rows, row)
	}
	return rows
}
