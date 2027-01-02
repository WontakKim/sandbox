package config

import (
	"slices"
	"testing"
)

func TestMergeAndPrecedence(t *testing.T) {
	global := parsed(t, `default_image: ruby
share: [~/docs]
ssh: {known_hosts: false, forward_agent: true}
claude: {instructions: false, rules: true, skills: [read]}
codex: {skills: [read]}
env: [MASKED, A=original, KEEP]
git: {user: {name: dev, email: a}}
network: {default: deny, rules: [{allow: 10.0.0.1}], forward: [2000], reverse: [3000]}`)
	project := parsed(t, `default_image: codex
share: []
ssh: {forward_agent: false}
claude: {rules: false, skills: []}
codex: {}
env: [MASKED=, A=project]
git: {}
network: {rules: [], forward: [4000], reverse: []}
trust_host_cas: false`)
	s, err := merge(global, project, Options{Forward: []int{5000, 5000}})
	if err != nil {
		t.Fatal(err)
	}
	if s.DefaultImage != "codex" || *s.TrustHostCAs || len(s.Share) != 0 ||
		*s.SSH.KnownHosts || *s.SSH.ForwardAgent || *s.Claude.Instructions ||
		*s.Claude.Rules || len(s.Claude.Skills) != 0 || !slices.Equal(s.Codex.Skills, []string{"read"}) ||
		s.Git.User["name"] != "dev" {
		t.Fatal(s)
	}
	slices.Sort(s.Env)
	if !slices.Equal(s.Env, []string{"A=project", "KEEP", "MASKED="}) ||
		s.Network.Default != "deny" || len(s.Network.Rules) != 0 || !slices.Equal(s.Network.Forward, []int{5000}) ||
		len(s.Network.Reverse) != 0 {
		t.Fatal(s)
	}
	s, err = merge(global, parsed(t, `env: []`), Options{Reverse: []int{4000}})
	if err != nil || len(s.Env) != 0 || !slices.Equal(s.Network.Forward, []int{2000}) || !slices.Equal(s.Network.Reverse, []int{4000}) || len(s.Network.Rules) != 1 {
		t.Fatal(s, err)
	}
	ports := make([]int, 11000)
	for i := range ports {
		ports[i] = 10000 + i
	}
	if _, err = merge(global, project, Options{Forward: ports}); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []Options{{Reverse: ports}, {Reverse: []int{1}}, {Image: "../x"}} {
		if _, err = merge(global, project, bad); err == nil {
			t.Error("unsafe CLI override")
		}
	}
}
