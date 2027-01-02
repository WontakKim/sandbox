package workspace

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"

	"sbx/cmd/host/config"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
)

type authority struct {
	request    *request
	home       string
	hostCAs    []byte
	definition *image.Definition
}

// Only an explicit build reads a global recipe. A global launch pins the published image.
func (r *request) captureDefinition(home string) (*image.Definition, error) {
	if !r.plan.WorkspaceImage {
		ref, err := image.Reference(r.plan.Image)
		if err != nil {
			return nil, err
		}
		if r.launch != nil && strings.HasPrefix(ref, "global/") {
			return nil, nil
		}
		return image.CaptureNamed(filepath.Join(home, ".sbx"), r.plan.Image)
	}
	w := r.workspace
	info, err := os.Stat(w.Path)
	if err != nil || storage.Identity(info) != w.Directory {
		return nil, errors.New("project changed before image capture")
	}
	d, err := image.CaptureWorkspace(w.Path, info, w.ID)
	if err == nil && d == nil {
		return nil, errors.New("the selected project Containerfile is missing")
	}
	return d, err
}

func (r *request) captureAuthority(home string) (*authority, error) {
	if err := r.checkWorkspace(); err != nil {
		return nil, err
	}
	if err := r.plan.Recheck(); err != nil {
		return nil, err
	}
	cas, err := r.plan.HostCAs()
	if err != nil {
		return nil, err
	}
	d, err := r.captureDefinition(home)
	if err != nil {
		return nil, err
	}
	return &authority{request: r, home: home, hostCAs: cas, definition: d}, nil
}

// Hold only across the final recheck and publication or admission, never across user input or execution.
func (a *authority) fence(ctx context.Context) (func(), error) {
	if a.request.workspace == (state.Workspace{}) {
		// Named builds use no project authority.
		return func() {}, ctx.Err()
	}
	return lockAuthority(ctx, a.home, a.request.workspace)
}

func lockAuthority(ctx context.Context, home string, w state.Workspace) (func(), error) {
	lock, err := storage.Acquire(ctx, filepath.Join(home, ".sbx/state/locks", "authority-"+w.ID+".lock"))
	if err != nil {
		return nil, err
	}
	return func() { lock.Close() }, nil
}

func (a *authority) checkAccess(ctx context.Context, install installation, access *config.Access) error {
	if access == nil {
		return errors.New("missing approved Host access")
	}
	if err := a.recheck(ctx); err != nil {
		return err
	}
	if err := access.Recheck(); err != nil {
		return err
	}
	return install.preflight(a.request.workspace, access.Mounts)
}

func (a *authority) recheck(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	current, err := a.request.captureAuthority(a.home)
	if err != nil {
		return err
	}
	if !bytes.Equal(a.hostCAs, current.hostCAs) {
		return errors.New("Host CA certificates changed; review them before trying again")
	}
	// The image store pins the parent manifest. Compare the selected parent and local inputs here.
	before, after := a.definition, current.definition
	if before == nil && after == nil {
		return ctx.Err()
	}
	if before == nil || after == nil || before.Parent() != after.Parent() || before.InputDigest("") != after.InputDigest("") {
		return errors.New("image inputs changed; review the Containerfile and its inputs before trying again")
	}
	return ctx.Err()
}
