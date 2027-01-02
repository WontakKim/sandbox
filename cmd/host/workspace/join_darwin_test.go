package workspace

import (
	"os"
	"testing"

	"sbx/cmd/host/config"
	"sbx/proto/host"
)

func TestWorkspacePolicy(t *testing.T) {
	h := requestFixture(t)
	checkRequest(t, os.Mkdir(h.owner.Path+"/.sbx", 0700))
	settings := h.owner.Path + "/.sbx/config.yaml"
	putRequestFile(t, settings, "trust_host_cas: false\n")
	project := config.Project{Home: h.home, Path: h.owner.Path, WorkspaceID: h.owner.ID, Identity: config.Identity(h.owner.Directory)}
	resolve := func(f, r []uint32, noConfig, restricted bool) *request {
		l := &host.Launch{Workspace: h.owner.Path, OperationId: "op", Command: host.Launch_RUN, NoConfig: noConfig, Forward: f, Reverse: r}
		opts, err := launchOptions(l)
		checkRequest(t, err)
		plan, err := project.Resolve(opts, func(config.Review) (config.Decision, error) {
			if restricted {
				return config.Restrict, nil
			}
			return config.Approve, nil
		})
		checkRequest(t, err)
		return &request{plan: plan, workspace: h.owner, launch: l}
	}
	f, r := []uint32{3001, 3000}, []uint32{4123}
	resolve(nil, nil, false, false)
	record := h.home + "/.sbx/state/trust/" + h.owner.ID + ".json"
	beforePorts, err := os.ReadFile(record)
	checkRequest(t, err)
	active := resolve(f, r, false, false)
	check := func(want bool, joining *request) {
		t.Helper()
		if active.compatible(h.home, joining) != want {
			t.Errorf("join with %+v: want %t", joining.plan.Network, want)
		}
	}
	check(true, resolve(nil, r, false, false))
	check(true, resolve(f, nil, false, false))
	check(true, resolve(nil, nil, false, false))
	check(false, resolve([]uint32{3000}, r, false, false))
	check(false, resolve(f, []uint32{4124}, false, false))
	check(false, resolve(nil, nil, true, false))
	// Restore an earlier valid record from this very epoch: project trust
	// still matches, but neither port grant is present anymore.
	joining := resolve(nil, nil, false, false)
	explicit := resolve(f, r, false, false)
	checkRequest(t, os.WriteFile(record, beforePorts, 0600))
	if !active.plan.SameTrust(joining.plan) {
		t.Fatal("fixture lost matching trust epoch")
	}
	check(false, joining)
	check(false, explicit)
	active = resolve(f, r, false, false)
	putRequestFile(t, settings, "trust_host_cas: false\nenv: [MODE=test]\n")
	check(true, resolve(f, r, false, false))
	putRequestFile(t, settings, "trust_host_cas: false\nnetwork:\n  reverse: []\n")
	check(false, resolve(f, nil, false, false))
	putRequestFile(t, settings, "trust_host_cas: false\nnetwork:\n  default: deny\n")
	check(false, resolve(f, r, false, false))
	putRequestFile(t, settings, "trust_host_cas: false\nnetwork:\n  reverse: [4100]\n")
	active = resolve(nil, nil, false, false)
	putRequestFile(t, settings, "trust_host_cas: false\n")
	check(false, resolve(nil, nil, false, false))
	active = resolve(f, r, false, false)
	checkRequest(t, project.Revoke())
	check(false, resolve(nil, nil, false, true))
	check(false, resolve(f, r, false, false))
}
