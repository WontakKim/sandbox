package workspace

import (
	"slices"

	"sbx/cmd/host/config"
)

func (active *request) compatible(home string, joining *request) bool {
	if !active.plan.SameTrust(joining.plan) {
		return false
	}
	a, b := active.plan.Network, joining.plan.Network
	if a.Default != b.Default || !slices.Equal(a.Rules, b.Rules) {
		return false
	}
	// Only a CLI override persists when omitted. An explicit empty
	// configuration list is a request to clear that direction.
	matches := func(current, next []int, override []uint32) bool {
		return slices.Equal(current, next) || next == nil && len(override) > 0 && !joining.launch.NoConfig && !joining.plan.Restricted
	}
	if !matches(a.Forward, b.Forward, active.launch.Forward) || !matches(a.Reverse, b.Reverse, active.launch.Reverse) {
		return false
	}
	if len(a.Forward) == 0 && len(a.Reverse) == 0 {
		return true
	}
	// A matching trust epoch is not proof that the effective grants are still
	// approved. Resolve the effective ports without prompting or expanding access.
	w := joining.workspace
	project := config.Project{Home: home, Path: w.Path, WorkspaceID: w.ID, Identity: config.Identity(w.Directory)}
	plan, err := project.Resolve(config.Options{Image: joining.launch.Image, NoConfig: joining.launch.NoConfig, Forward: a.Forward, Reverse: a.Reverse}, nil)
	return err == nil && joining.plan.SameTrust(plan) && joining.plan.Recheck() == nil
}
