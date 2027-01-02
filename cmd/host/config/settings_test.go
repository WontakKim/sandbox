package config

import (
	"strings"
	"testing"
)

func parsed(t *testing.T, text string) settings {
	t.Helper()
	s, err := parse([]byte(text))
	if err != nil {
		t.Fatal(err)
	}
	return s
}

func reject(t *testing.T, texts ...string) {
	t.Helper()
	for _, text := range texts {
		if _, err := parse([]byte(text)); err == nil || strings.Contains(err.Error(), "private-marker") {
			t.Errorf("invalid or sensitive diagnostic for %.100q: %v", text, err)
		}
	}
}

func TestNamedWorkspace(t *testing.T) {
	for _, name := range []string{"workspace", "workspace-" + strings.Repeat("a", 48)} {
		p := fixture(t)
		put(t, p.Path+"/.sbx/config.yaml", "default_image: "+name)
		check := func(o Options) {
			t.Helper()
			plan, err := p.Resolve(o, allow)
			if err != nil || plan.WorkspaceImage || plan.Image != name {
				t.Errorf("expected named image %q for %+v, got error %v", name, o, err)
			}
		}
		check(Options{})
		put(t, p.Path+"/.sbx/config.yaml", "default_image: ubuntu")
		put(t, p.Path+"/.sbx/Containerfile", "FROM scratch")
		check(Options{Image: name})
		check(Options{Image: name, Build: true})
	}
}

func TestStrictSettings(t *testing.T) {
	for _, text := range []string{"", "# empty", "{}"} {
		parsed(t, text)
	}
	s := parsed(t, "default_image: ruby-1\ntrust_host_cas: false\n#"+strings.Repeat("x", 65536-len("default_image: ruby-1\ntrust_host_cas: false\n#")))
	if s.DefaultImage != "ruby-1" || s.TrustHostCAs == nil || *s.TrustHostCAs {
		t.Fatal(s)
	}
	parsed(t, "default_image: 'yes'")
	parsed(t, "default_image: workspace-"+strings.Repeat("a", 48))
	for _, reserved := range []string{"run", "exec", "trust", "images", "build", "cache", "ls", "ps", "shell", "stop", "sbx-staging", "workspace/id"} {
		reject(t, "default_image: "+reserved)
		if _, err := merge(settings{}, settings{}, Options{Image: reserved}); err == nil {
			t.Errorf("accepted --image %s", reserved)
		}
	}
	reject(t, "#"+strings.Repeat("x", 65536), "#\xff", "null", "---", "[]",
		"private-marker: [", "private-marker: 1", "vm: {}", "default_image: ubuntu\n---\n{}",
		"{}\n---\n[", "default_image: &a ubuntu", "&root {default_image: *root}",
		"!!map {}", "!!str default_image: ubuntu", "default_image: ! ubuntu",
		"default_image: !!str ubuntu", "default_image: ubuntu\n'default_image': ubuntu",
		"default_image: null", "default_image: 1", "default_image: yes", "default_image: 1:02",
		"default_image: ../private-marker", "default_image: ls", "default_image: sbx-private-marker",
		"default_image: ''")
	for _, v := range []string{"'false'", "True", "yes", "OFF", "0", "null", "[]", "{}"} {
		reject(t, "trust_host_cas: "+v)
	}
}
