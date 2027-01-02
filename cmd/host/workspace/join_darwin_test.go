package workspace

import (
	"context"
	"errors"
	"os"
	"slices"
	"testing"
	"testing/synctest"
	"time"

	"sbx/cmd/host/config"
	"sbx/cmd/host/image"
	"sbx/proto"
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
	for _, tc := range []struct {
		failure string
		mount   time.Duration
	}{{"", time.Second}, {"", 5 * time.Second}, {"health", 0}, {"mount", 0}, {"lost during mount", 0}, {"policy", 0}} {
		joining := resolve(nil, nil, false, false)
		if tc.failure == "policy" {
			joining = resolve([]uint32{3000}, r, false, false)
		}
		synctest.Test(t, func(t *testing.T) {
			checkWorkspaceJoin(t, h.home, active, joining, tc.failure, tc.mount)
		})
	}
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

func checkWorkspaceJoin(t *testing.T, home string, active, joining *request, failure string, mountDelay time.Duration) {
	t.Helper()
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	joining.launch.Terminal = &rpc.Window{Rows: 24, Columns: 80}
	joining.launch.Isolated = true
	var events []*host.ExecuteEvent
	joining.execute = commandStream{ctx: ctx, onEvent: func(e *host.ExecuteEvent) {
		time.Sleep(7 * time.Second) // Stream delivery is not part of setup.
		events = append(events, e)
	}}
	mounted := false
	var verified time.Time
	s := service{home: home, active: active, health: func() error {
		if mounted {
			time.Sleep(3 * time.Second)
			verified = time.Now()
		} else {
			time.Sleep(2 * time.Second)
		}
		if failure == "health" || failure == "lost during mount" && mounted {
			return errors.New("monitor lost")
		}
		return nil
	}}
	pin := &image.Pin{}
	s.boot.mounts.Store(pin.Manifest.Digest, func() error {
		if failure == "mount" {
			return errors.New("mount failed")
		}
		time.Sleep(mountDelay)
		mounted = true
		return nil
	})
	job := command{admission: &admission{ctx: ctx, cancel: cancel}, authority: &authority{request: joining}}
	start := time.Now()
	err := s.mount(&job, pin)
	if failure != "" {
		if err == nil || len(events) != 0 {
			t.Fatalf("reported ready despite %s failure: %v %v", failure, events, err)
		}
		return
	}
	checkRequest(t, err)
	if len(events) != 1 || !mounted {
		t.Fatalf("expected a verified join, not fresh preparation: %v", events)
	}
	p := events[0].GetWorkspaceProgress()
	if got, want := time.Duration(p.GetElapsedNanos()), verified.Sub(start); got != want {
		t.Fatalf("join took %v through final health check, Host reported %v", want, got)
	}
	if p.GetPhase() != host.WorkspaceProgress_JOINED || !p.Isolated ||
		len(p.Forward) != 2 || !slices.Contains(p.Forward, 3000) || !slices.Contains(p.Forward, 3001) || !slices.Equal(p.Reverse, []uint32{4123}) {
		t.Fatalf("missing measured join with inherited port policy: %v", p)
	}
}
