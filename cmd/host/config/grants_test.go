package config

import (
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

func saveTrust(t *testing.T, p Project) func() {
	t.Helper()
	file := p.Home + "/.sbx/state/trust/" + p.WorkspaceID + ".json"
	data, err := os.ReadFile(file)
	must(t, err)
	return func() { must(t, os.WriteFile(file, data, 0600)) }
}

func TestWithdrawnImport(t *testing.T) {
	p := fixture(t)
	file := p.Path + "/.sbx/config.yaml"
	put(t, file, "env: [GIT_CONFIG_SYSTEM=]")
	before := resolved(t, p)
	restore := saveTrust(t, p)
	put(t, file, "env: [GIT_CONFIG_SYSTEM=, TOKEN]")
	plan := resolved(t, p)
	input := Input{Environment: map[string]string{"TOKEN": "fixture"}}
	_, err := plan.Process(input)
	must(t, err)
	bypass, err := p.Resolve(Options{NoConfig: true}, nil)
	must(t, err)

	restore()
	if !before.SameTrust(plan) {
		t.Fatal("only the approved permissions changed")
	}
	must(t, bypass.Recheck())
	if plan.Recheck() == nil {
		t.Error("accepted a plan missing current import permission")
	}
	if _, err := plan.Process(input); err == nil {
		t.Error("forwarded a withdrawn Host variable")
	}
	if _, err := p.Resolve(Options{}, nil); err == nil {
		t.Fatal("fresh request inherited the withdrawn import")
	}
	fresh := resolved(t, p)
	if !plan.SameTrust(fresh) {
		t.Fatal("reauthorizing an import changed project trust")
	}
	_, err = fresh.Process(input)
	must(t, err)
}

func TestWithdrawnImportDuringApproval(t *testing.T) {
	p := fixture(t)
	resolved(t, p)
	restore := saveTrust(t, p)
	file := p.Path + "/.sbx/config.yaml"
	put(t, file, "env: [FIRST]")
	resolved(t, p)
	put(t, file, "env: [FIRST, SECOND]")
	asked := false
	_, err := p.Resolve(Options{}, func(r Review) (Decision, error) {
		if len(r.Grants) != 1 || r.Grants[0].Kind != "env" || r.Grants[0].Name != "SECOND" {
			t.Fatalf("expected only the new import for review: %+v", r.Grants)
		}
		asked = true
		restore()
		return Approve, nil
	})
	if !asked || err == nil {
		t.Error("pending approval ignored withdrawal of the first import")
	}
	put(t, file, "env: [FIRST]")
	if _, err := p.Resolve(Options{}, nil); err == nil {
		t.Fatal("consent for SECOND restored FIRST without review")
	}
}

func TestWithdrawnFile(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/.codex/AGENTS.md", "fixture")
	plan := resolved(t, p)
	restore := saveTrust(t, p)
	image := Image{Command: "codex"}
	access, err := plan.Authorize(image, "", allow)
	must(t, err)
	if len(access.Mounts) != 1 {
		t.Fatal("expected the instructions file")
	}
	must(t, access.Recheck())
	other, err := plan.Authorize(Image{Command: "bash"}, "", nil)
	must(t, err)

	restore()
	must(t, other.Recheck())
	if access.Recheck() == nil {
		t.Error("unchanged file retained its withdrawn permission")
	}
	if _, err := plan.Authorize(image, "", nil); err == nil {
		t.Error("stale plan reused the file without current approval")
	}
	fresh, err := p.Resolve(Options{}, nil)
	must(t, err)
	if _, err := fresh.Authorize(image, "", nil); err == nil {
		t.Fatal("fresh request inherited the withdrawn file")
	}
	approved, err := fresh.Authorize(image, "", allow)
	must(t, err)
	must(t, approved.Recheck())
}

func TestReviewEffectiveNetworkAndCredentials(t *testing.T) {
	p := fixture(t)
	local := p.Path + "/.sbx/config.yaml"
	put(t, local, "trust_host_cas: false\nenv: [MODE=private-marker]\nnetwork: {default: deny, reverse: [4010]}")
	var grants []Grant
	decide := func(r Review) (Decision, error) { grants = append(grants, r.Grants...); return Approve, nil }
	_, err := p.Resolve(Options{}, decide)
	must(t, err)
	has := func(kind, name string) bool {
		return slices.ContainsFunc(grants, func(g Grant) bool { return g.Kind == kind && g.Name == name })
	}
	if !has("reverse", "4010") || !has("git", "") {
		t.Fatal(grants)
	}
	grants = nil
	put(t, local, "env: [TOKEN, MODE=private-marker]\nnetwork: {default: deny, rules: [{allow: 10.0.0.2}], reverse: [4010, 4020], forward: [8080]}")
	if _, err = p.Resolve(Options{}, nil); err == nil {
		t.Fatal("unapproved escalation")
	}
	_, err = p.Resolve(Options{Forward: []int{8081}}, decide)
	must(t, err)
	if !has("reverse", "4020") || has("reverse", "4010") || !has("forward", "8081") ||
		has("forward", "8080") || !has("env", "TOKEN") || !has("host-cas", "") ||
		!has("allow", "10.0.0.2") {
		t.Fatal(grants)
	}
	data, err := os.ReadFile(p.Home + "/.sbx/state/trust/fixture.json")
	must(t, err)
	if strings.Contains(string(data), "private-marker") {
		t.Fatal("secret persisted")
	}
	put(t, local, "env: [TOKEN]\nnetwork: {default: deny, reverse: [4020]}")
	_, err = p.Resolve(Options{}, nil)
	must(t, err)
	put(t, local, "env: [OTHER]")
	_, err = p.Resolve(Options{}, func(r Review) (Decision, error) { must(t, p.Revoke()); return Approve, nil })
	if err == nil {
		t.Fatal("revoked pending grant")
	}
	if _, err = p.Resolve(Options{}, nil); err == nil {
		t.Fatal("pending grant revived trust")
	}
}

func TestConcurrentGrantsAndAdmission(t *testing.T) {
	p := fixture(t)
	resolved(t, p)
	ready := make(chan struct{}, 2)
	proceed := make(chan struct{})
	results := make(chan error, 2)
	ports := []int{5151, 5152}
	for _, port := range ports {
		go func() {
			_, err := p.Resolve(Options{Reverse: []int{port}}, func(r Review) (Decision, error) { ready <- struct{}{}; <-proceed; return Approve, nil })
			results <- err
		}()
	}
	for range ports {
		select {
		case <-ready:
		case err := <-results:
			close(proceed)
			t.Fatalf("missing review: %v", err)
		case <-time.After(5 * time.Second):
			close(proceed)
			t.Fatal("approval blocked another request")
		}
	}
	close(proceed)
	for range ports {
		must(t, <-results)
	}
	both, err := p.Resolve(Options{Reverse: ports}, nil)
	must(t, err)
	must(t, both.Recheck())
}

func TestMaskedConfigurationChangeDuringAccessReview(t *testing.T) {
	p := fixture(t)
	resolved(t, p)
	put(t, p.Path+"/.sbx/config.yaml", "env: [TOKEN]")
	_, err := p.Resolve(Options{Image: "pi"}, func(r Review) (Decision, error) {
		put(t, p.Home+"/.sbx/config.yaml", "default_image: ruby")
		return Approve, nil
	})
	if err == nil {
		t.Fatal("accepted masked change")
	}
	if _, err = p.Resolve(Options{}, nil); err == nil {
		t.Fatal("saved stale escalation")
	}
}
