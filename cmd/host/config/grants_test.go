package config

import (
	"os"
	"slices"
	"strings"
	"testing"
	"time"
)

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
