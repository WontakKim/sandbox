package config

import (
	"errors"
	"os"
	"reflect"
	"slices"
	"testing"
)

func allow(Review) (Decision, error)      { return Approve, nil }
func restricted(Review) (Decision, error) { return Restrict, nil }
func resolved(t *testing.T, p Project) *Plan {
	t.Helper()
	plan, err := p.Resolve(Options{}, allow)
	must(t, err)
	return plan
}

func TestSameTrustAcrossProcessSettings(t *testing.T) {
	p := fixture(t)
	file := p.Path + "/.sbx/config.yaml"
	put(t, file, "env: [MODE=first]")
	first := resolved(t, p)
	image := Image{Command: "bash"}
	access, err := first.Authorize(image, "", allow)
	must(t, err)
	must(t, access.Recheck())

	put(t, file, "env: [MODE=second]")
	next, err := p.Resolve(Options{}, nil)
	must(t, err)
	if !first.SameTrust(next) || !next.SameTrust(first) {
		t.Fatal("process-only settings changed project trust")
	}
	if first.Recheck() == nil || access.Recheck() == nil {
		t.Fatal("trust match reauthorized stale inputs")
	}
	must(t, next.Recheck())
	current, err := next.Authorize(image, "", nil)
	must(t, err)
	must(t, current.Recheck())
}

func TestSameTrustLifetime(t *testing.T) {
	p := fixture(t)
	first := resolved(t, p)
	must(t, p.Revoke())
	second := resolved(t, p)
	if first.SameTrust(second) || second.SameTrust(first) {
		t.Fatal("reapproval inherited revoked trust")
	}

	dir := p.Home + "/.sbx/state/trust"
	must(t, os.Rename(dir, dir+"-previous"))
	must(t, os.Mkdir(dir, 0700))
	name := "/" + p.WorkspaceID + ".json"
	must(t, os.Rename(dir+"-previous"+name, dir+name))
	if second.SameTrust(resolved(t, p)) {
		t.Fatal("replacement trust directory inherited the previous lifetime")
	}
}

func TestSameTrustLaunchModes(t *testing.T) {
	p := fixture(t)
	put(t, p.Path+"/.sbx/Containerfile", "FROM scratch")
	resolve := func(project Project, options Options, decide Decide) *Plan {
		t.Helper()
		plan, err := project.Resolve(options, decide)
		must(t, err)
		return plan
	}
	bypass := Options{NoConfig: true}
	limited := resolve(p, Options{}, restricted)
	if !limited.SameTrust(resolve(p, Options{}, restricted)) ||
		limited.SameTrust(resolve(p, bypass, restricted)) ||
		limited.SameTrust(resolve(fixture(t), Options{}, restricted)) {
		t.Fatal("restricted trust must match the same project and mode only")
	}
	trusted := resolved(t, p)
	bare := resolve(p, bypass, nil)
	if !bare.SameTrust(resolve(p, bypass, nil)) || bare.SameTrust(limited) {
		t.Fatal("--no-config trust must match only the same launch mode")
	}
	for name, other := range map[string]*Plan{
		"restricted":        limited,
		"no config":         bare,
		"different project": resolved(t, fixture(t)),
		"workspace build":   resolve(p, Options{Build: true}, allow),
		"named build":       resolve(p, Options{Build: true, Image: "ubuntu"}, nil),
		"missing":           nil,
	} {
		if trusted.SameTrust(other) || other.SameTrust(trusted) {
			t.Error("trusted launch matched", name)
		}
	}
	if new(Plan).SameTrust(new(Plan)) {
		t.Fatal("unresolved plans have no project trust")
	}
}

func TestDefaultApprovalScope(t *testing.T) {
	p := fixture(t)
	want := []Grant{{Kind: "host-cas"}, {Kind: "git"}, {Kind: "allow", Name: "*"}}
	calls := 0
	_, err := p.Resolve(Options{}, func(r Review) (Decision, error) {
		calls++
		if !r.Initial || r.Path != p.Path || len(r.Grants) != len(want) {
			t.Fatalf("unexpected review: %+v", r)
		}
		for _, grant := range want {
			if !slices.ContainsFunc(r.Grants, func(g Grant) bool { return reflect.DeepEqual(g, grant) }) {
				t.Fatalf("missing %+v in %+v", grant, r)
			}
		}
		return ApproveDefaults, nil
	})
	must(t, err)
	if calls != 1 {
		t.Fatalf("got %d reviews, want one", calls)
	}
	next, err := p.Resolve(Options{}, nil)
	must(t, err)
	if !next.trust.covers(want) || len(next.trust.Grants) != len(want) {
		t.Fatal("saved permissions do not match the review")
	}
}

func TestDefaultApprovalChanged(t *testing.T) {
	for _, change := range []string{"global", "local", "recipe", "settings directory", "project", "revoked", "reviewed grant"} {
		t.Run(change, func(t *testing.T) {
			p := fixture(t)
			dir := p.Path + "/.sbx"
			must(t, os.Mkdir(dir, 0700))
			reviewed := false
			_, err := p.Resolve(Options{}, func(r Review) (Decision, error) {
				if !r.Initial || len(r.Grants) == 0 || reviewed {
					t.Fatal("expected one combined review")
				}
				reviewed = true
				switch change {
				case "global":
					put(t, p.Home+"/.sbx/config.yaml", "{}")
				case "local":
					put(t, dir+"/config.yaml", "env: [TOKEN]")
				case "recipe":
					put(t, dir+"/Containerfile", "FROM sbx/ubuntu:latest")
				case "settings directory":
					must(t, os.Rename(dir, dir+"-old"))
					must(t, os.Mkdir(dir, 0700))
				case "project":
					must(t, os.Rename(p.Path, p.Path+"-old"))
					must(t, os.Mkdir(p.Path, 0700))
					must(t, os.Rename(p.Path+"-old/.sbx", dir))
				case "revoked":
					must(t, p.Revoke())
				case "reviewed grant":
					r.Grants[0] = Grant{Kind: "env", Name: "TOKEN"}
				}
				return ApproveDefaults, nil
			})
			if !reviewed || err == nil {
				t.Fatalf("expected rejection after review, reviewed=%v, err=%v", reviewed, err)
			}
			if change == "project" {
				must(t, os.Rename(p.Path, p.Path+"-new"))
				must(t, os.Rename(p.Path+"-old", p.Path))
			}
			if _, err := p.Resolve(Options{NoConfig: true}, nil); !errors.Is(err, denied) {
				t.Fatalf("expected untrusted project after rejection, got %v", err)
			}
		})
	}
}

func TestTrustAloneDoesNotGrantDefaults(t *testing.T) {
	p := fixture(t)
	_, err := p.Resolve(Options{}, func(r Review) (Decision, error) {
		if r.Initial {
			return Approve, nil
		}
		return Cancel, nil
	})
	if !errors.Is(err, denied) {
		t.Fatalf("trust alone authorized defaults: %v", err)
	}
	if _, err := p.Resolve(Options{NoConfig: true}, nil); err == nil {
		t.Fatal("saved trust despite refusal")
	}
}

func TestSeparateTrust(t *testing.T) {
	for _, tc := range []struct {
		name    string
		options Options
	}{
		{"global YAML", Options{}},
		{"project YAML", Options{}},
		{"recipe", Options{}},
		{"build", Options{Build: true}},
		{"forward", Options{Forward: []int{8080}}},
		{"reverse", Options{Reverse: []int{8080}}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := fixture(t)
			switch tc.name {
			case "global YAML":
				put(t, p.Home+"/.sbx/config.yaml", "")
			case "project YAML":
				put(t, p.Path+"/.sbx/config.yaml", "{}")
			case "recipe", "build":
				put(t, p.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu:latest")
			}
			var reviews []Review
			_, err := p.Resolve(tc.options, func(r Review) (Decision, error) {
				reviews = append(reviews, r)
				if r.Initial {
					return Approve, nil
				}
				return Cancel, nil
			})
			if !errors.Is(err, denied) || len(reviews) != 2 ||
				!reviews[0].Initial || len(reviews[0].Grants) != 0 ||
				reviews[1].Initial || len(reviews[1].Grants) == 0 {
				t.Fatalf("expected trust then separate access review: %+v, %v", reviews, err)
			}
			if _, err := p.Resolve(Options{NoConfig: true}, nil); err == nil {
				t.Fatal("declined access saved project trust")
			}
		})
	}
}

func TestFirstChoiceAndRevoke(t *testing.T) {
	p := fixture(t)
	local := p.Path + "/.sbx/config.yaml"
	put(t, local, "invalid: true")
	put(t, p.Path+"/.sbx/Containerfile", "FROM scratch")
	put(t, p.Home+"/.sbx/config.yaml", "default_image: ruby\nenv: [TOKEN]\nssh: {forward_agent: true}")
	for _, decide := range []Decide{nil, func(Review) (Decision, error) { return Cancel, nil }, func(Review) (Decision, error) { return Approve, errors.New("prompt failed") }} {
		if _, err := p.Resolve(Options{}, decide); err == nil {
			t.Fatal("admitted without approval")
		}
	}
	plan, err := p.Resolve(Options{}, restricted)
	must(t, err)
	if !plan.Restricted || plan.Image != "ubuntu" || plan.WorkspaceImage || plan.TrustHostCAs || len(plan.settings.Env) > 0 {
		t.Fatal("restricted launch applied settings")
	}
	if _, err = p.Resolve(Options{Build: true}, restricted); err == nil {
		t.Fatal("restricted build")
	}
	if _, err = p.Resolve(Options{}, nil); err == nil {
		t.Fatal("restricted choice persisted")
	}
	plan, err = p.Resolve(Options{NoConfig: true}, allow)
	must(t, err)
	if plan.Restricted || plan.TrustHostCAs || plan.WorkspaceImage {
		t.Fatal("--no-config is not restricted")
	}
	put(t, local, "{}")
	first := resolved(t, p)
	must(t, first.Recheck())
	put(t, p.Path+"/ordinary", "changed")
	must(t, first.Recheck())
	put(t, p.Path+"/.sbx/Containerfile", "FROM sbx/ubuntu")
	if first.Recheck() == nil {
		t.Fatal("stale recipe")
	}
	next, err := p.Resolve(Options{}, nil)
	must(t, err)
	if !next.WorkspaceImage {
		t.Fatal("trusted recipe not selected")
	}
	file := p.Home + "/.sbx/state/trust/" + p.WorkspaceID + ".json"
	info, err := os.Lstat(file)
	must(t, err)
	if !info.Mode().IsRegular() || info.Mode().Perm() != 0600 {
		t.Fatal(info.Mode())
	}
	must(t, p.Revoke())
	if next.Recheck() == nil {
		t.Fatal("revoked launch remained valid")
	}
	if _, err = p.Resolve(Options{}, nil); err == nil {
		t.Fatal("revoked project trusted")
	}
	resolved(t, p)
	if next.Recheck() == nil {
		t.Fatal("reapproval revived an earlier admission")
	}
	must(t, os.Chmod(file, 0644))
	if _, err = p.Resolve(Options{}, allow); err == nil {
		t.Fatal("unsafe record")
	}
}

func TestTrustBindsToDirectoryAndSettings(t *testing.T) {
	p := fixture(t)
	local := p.Path + "/.sbx/config.yaml"
	put(t, local, "default_image: pi")
	for _, replace := range []func(){func() { put(t, local, "default_image: ubuntu") }, func() { must(t, os.Rename(p.Path+"/.sbx", p.Path+"/old")); put(t, local, "default_image: ubuntu") }, func() { must(t, p.Revoke()) }} {
		_, err := p.Resolve(Options{Image: "ruby"}, func(review Review) (Decision, error) {
			if !review.Initial || review.Path != p.Path {
				t.Fatal(review)
			}
			replace()
			return Approve, nil
		})
		if err == nil {
			t.Fatal("approval survived a changed input")
		}
	}
	plan := resolved(t, p)
	must(t, os.Rename(p.Path, p.Path+"-old"))
	must(t, os.Mkdir(p.Path, 0700))
	if plan.Recheck() == nil {
		t.Fatal("replaced project")
	}
	if _, err := p.Resolve(Options{}, allow); err == nil {
		t.Fatal("wrong directory identity")
	}
	other := fixture(t)
	other.Home = p.Home
	if _, err := other.Resolve(Options{}, nil); err == nil {
		t.Fatal("copied workspace ID")
	}
	other.WorkspaceID = "../outside"
	if _, err := other.Resolve(Options{}, allow); err == nil {
		t.Fatal("unbounded record path")
	}
}

func TestReplacedApprovalDirectory(t *testing.T) {
	p := fixture(t)
	dir := p.Home + "/.sbx/state/trust"
	_, err := p.Resolve(Options{NoConfig: true}, func(r Review) (Decision, error) {
		must(t, os.Rename(dir, dir+"-previous"))
		must(t, os.Mkdir(dir, 0700))
		return Approve, nil
	})
	if err == nil {
		t.Fatal("approval outlived its locked trust directory")
	}
	if _, err = p.Resolve(Options{NoConfig: true}, nil); err == nil {
		t.Fatal("persisted stale approval")
	}
}

func TestRejectRedirectedTrust(t *testing.T) {
	for _, name := range []string{"state", "state/trust", "state/trust/fixture.json"} {
		p := fixture(t)
		file := p.Home + "/.sbx/" + name
		put(t, file, "{}")
		must(t, os.Remove(file))
		must(t, os.Symlink(p.Path, file))
		if _, err := p.Resolve(Options{}, allow); err == nil {
			t.Fatal(name)
		}
		contents, err := os.ReadDir(p.Path)
		must(t, err)
		if len(contents) != 0 {
			t.Fatalf("wrote through %s", name)
		}
	}
}
