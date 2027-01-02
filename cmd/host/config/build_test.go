package config

import (
	"os"
	"testing"
)

func TestBuildScope(t *testing.T) {
	p := fixture(t)
	global := p.Home + "/.sbx/config.yaml"
	put(t, global, "default_image: pi\ntrust_host_cas: false\nenv: [MISSING]\nshare: [~/missing]\nssh: {forward_agent: true}")
	build := Project{Home: p.Home}
	plan, err := build.Resolve(Options{Build: true, Image: "ruby"}, nil)
	must(t, err)
	must(t, plan.Recheck())
	if plan.TrustHostCAs || plan.Image != "ruby" || plan.WorkspaceImage {
		t.Fatal("wrong named build scope")
	}
	if _, err := os.Stat(p.Home + "/.sbx/state"); !os.IsNotExist(err) {
		t.Fatal("named build created project state")
	}
	put(t, global, "trust_host_cas: true")
	if plan.Recheck() == nil {
		t.Fatal("ignored changed build settings")
	}
	put(t, global, "unknown: true")
	if _, err := build.Resolve(Options{Build: true, Image: "ubuntu"}, nil); err == nil {
		t.Fatal("invalid global config")
	}
	plan, err = build.Resolve(Options{Build: true, Image: "ubuntu", NoConfig: true}, nil)
	must(t, err)
	if plan.TrustHostCAs {
		t.Fatal("bypassed CA import")
	}
	put(t, p.Path+"/.sbx/Containerfile", "FROM scratch")
	o := Options{Build: true, NoConfig: true}
	for _, d := range []Decide{nil, restricted} {
		if _, err := p.Resolve(o, d); err == nil {
			t.Fatal("trusted recipe without consent")
		}
	}
	plan, err = p.Resolve(o, allow)
	must(t, err)
	if !plan.WorkspaceImage || plan.TrustHostCAs {
		t.Fatal("wrong workspace build scope")
	}
}

func TestRestrictedCannotEscalate(t *testing.T) {
	p := fixture(t)
	if _, err := p.Resolve(Options{Reverse: []int{4040}}, restricted); err == nil {
		t.Fatal("restricted launch granted host reverse port")
	}
}
