package config

import (
	"fmt"
	"slices"
	"strings"
	"testing"
)

func TestProcessAndToolSchema(t *testing.T) {
	parsed(t, `ssh: {known_hosts: true, forward_agent: false}
claude: {instructions: false, rules: true, agents: true, settings: true, sessions: false, skills: [review, A_b.2]}
codex: {instructions: true, skills: ['*']}
env: [TOKEN, MODE=test, EMPTY=, 'A=b=c']
git: {user: {name: 'Yes', email: 'user@example.invalid'}}`)
	for _, v := range []string{"null", "[false]", "[1]", "[=x]", "['2BAD']",
		"[A-B]", "['A =x']", "[PATH]", "[HOME=x]", "[SSH_AUTH_SOCK]", "[SBX_EXEC_test=]",
		"[BASH_ENV]", "[RANDOM]", "[A, A=private-marker]", `["A=private-marker\0"]`, `["A=\ud800"]`} {
		reject(t, "env: "+v)
	}
	for _, v := range []string{"[]", "null", "{name: a}", "{user: {}}",
		"{user: {name: a}}", "{user: {name: private-marker, email: 42}}", "{user: {name: '  ', email: e}}",
		"{user: {name: a, email: e, extra: x}}", "{user: {name: a, name: b, email: e}}"} {
		reject(t, "git: "+v)
	}
	reject(t, "ssh: {forward_agent: 1}", "ssh: {identity: true}", "codex: {settings: true}",
		"claude: {sessions: null}", "claude: {rules: 'true'}", "claude: {skills: [review, REVIEW]}",
		"codex: {skills: [review, '*']}", "codex: {skills: [../a]}", "claude: {skills: [a/b]}")
}

func TestNetworkSchema(t *testing.T) {
	s := parsed(t, `network: {default: deny, rules: [{allow: 192.168.127.1}, {deny: 10.2.3.4}], forward: [65535, 1024, 65535], reverse: []}`)
	if !slices.Equal(s.Network.Forward, []int{1024, 65535}) || s.Network.Reverse == nil || len(s.Network.Rules) != 2 {
		t.Fatal(s.Network)
	}
	for _, v := range []string{"null", "false", "[]", "{default: DENY}",
		"{rules: {}}", "{default: deny, default: deny}", "{rules: [{allow: 10.1.2.3, deny: 10.1.2.4}]}",
		"{rules: [{allow: 10.1.2.3}, {deny: 10.1.2.3}]}", "{rules: [{deny: 10.1.2.3, port: 443}]}",
		"{rules: [{block: 10.1.2.3}]}"} {
		reject(t, "network: "+v)
	}
	for _, ip := range []string{"0.1.2.3", "127.1.2.3", "169.254.1.2",
		"224.0.0.1", "239.255.255.255", "255.255.255.255", "192.168.127.0",
		"192.168.127.2", "192.168.127.255", "10.1.2.03", "10.1.2.3/24", "10.1.2.3:1234",
		"::ffff:10.1.2.3", "private-marker.example"} {
		reject(t, "network: {rules: [{allow: '"+ip+"'}]}")
	}
	for _, direction := range []string{"forward", "reverse"} {
		for _, p := range []string{"'3000'", "1024:1", "true", "3000.0", "1023", "65536", "01024", "0x1000", "2_000", "+3000"} {
			reject(t, "network: {"+direction+": ["+p+"]}")
		}
	}
	var rules strings.Builder
	rules.WriteString("network:\n rules:\n")
	for i := range 3072 {
		fmt.Fprintf(&rules, " - deny: 10.0.%d.%d\n", i/256, i%256)
	}
	if rules.Len() >= 65536 {
		t.Fatal("invalid fixture")
	}
	reject(t, rules.String())
}
