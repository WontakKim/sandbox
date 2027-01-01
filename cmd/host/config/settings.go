package config

import (
	"encoding/json"
	"errors"
	"io"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"

	"go.yaml.in/yaml/v4"
)

const maxConfigBytes = 64 << 10

var (
	imageName    = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	reservedName = regexp.MustCompile(`^(images|build|cache|ls|ps|shell|stop|run|exec|trust|sbx-.*)$`)
	ambiguous    = regexp.MustCompile(`^(yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF|[-+]?[1-9][0-9_]*(:[0-5]?[0-9])+)$`)
	invalidYAML  = errors.New("expected one UTF-8 YAML settings mapping with unique keys, literal types, no unknown fields, tags or aliases")
)

type Rule struct {
	Allow string `json:"allow,omitempty"`
	Deny  string `json:"deny,omitempty"`
}

type Network struct {
	Default string `json:"default"`
	Rules   []Rule `json:"rules"`
	Forward []int  `json:"-"`
	Reverse []int  `json:"reverse,omitempty"`
}

func (n *Network) validate() error {
	seen := map[string]bool{}
	for _, rule := range n.Rules {
		target := rule.Allow + rule.Deny
		ip, err := netip.ParseAddr(target)
		if (rule.Allow == "") == (rule.Deny == "") || err != nil || !ip.Is4() || seen[target] {
			return errors.New("each network rule requires one allow or deny action with a distinct IPv4 address")
		}
		if ip.IsLoopback() || ip.IsLinkLocalUnicast() || ip.IsMulticast() ||
			ip.As4()[0] == 0 || target == "255.255.255.255" ||
			(strings.HasPrefix(target, "192.168.127.") && target != "192.168.127.1") {
			return errors.New("unreachable IPv4 destination in network rules")
		}
		seen[target] = true
	}
	for _, ports := range []*[]int{&n.Forward, &n.Reverse} {
		for _, port := range *ports {
			if port < 1024 || port > 65535 {
				return errors.New("expected TCP ports from 1024 to 65535")
			}
		}
		slices.Sort(*ports)
		*ports = slices.Compact(*ports)
	}
	// The policy size bound includes reverse ports, not Host forwarding listeners.
	policy := *n
	if policy.Default == "" {
		policy.Default = "allow"
	}
	if policy.Rules == nil {
		policy.Rules = []Rule{}
	}
	if data, err := json.Marshal(policy); err != nil || len(data) > 64<<10 {
		return errors.New("network policy exceeds 64 KiB")
	}
	return nil
}

type settings struct {
	Network      Network
	Share        []share
	DefaultImage string `yaml:"default_image"`
	TrustHostCAs *bool  `yaml:"trust_host_cas"`
	Env          []string
	Git          struct{ User map[string]string }
	SSH          struct {
		KnownHosts   *bool `yaml:"known_hosts"`
		ForwardAgent *bool `yaml:"forward_agent"`
	}
	Claude struct {
		Instructions, Rules, Agents, Settings, Sessions *bool
		Skills                                          []string
	}
	Codex struct {
		Instructions *bool
		Skills       []string
	}
}

var (
	skillName   = regexp.MustCompile(`^[A-Za-z0-9_][A-Za-z0-9_.-]*$`)
	envName     = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)
	reservedEnv = strings.Fields(`HOME PATH SSH_AUTH_SOCK _ BASH BASHOPTS BASHPID DIRSTACK ENV EPOCHREALTIME EPOCHSECONDS EUID FUNCNAME GROUPS HISTCMD HISTFILESIZE HISTSIZE IFS LINENO OLDPWD OPTIND PIPESTATUS PPID PWD RANDOM SECONDS SHELLOPTS SHLVL SRANDOM UID`)
)

func (s *settings) validate() error {
	seen := map[string]bool{}
	for _, entry := range s.Env {
		key, _, _ := strings.Cut(entry, "=")
		if !envName.MatchString(key) || seen[key] || strings.HasPrefix(key, "SBX_") || strings.HasPrefix(key, "BASH_") || slices.Contains(reservedEnv, key) {
			return errors.New("invalid, reserved or duplicate environment name")
		}
		seen[key] = true
	}
	if user := s.Git.User; user != nil && (len(user) != 2 || strings.TrimSpace(user["name"]) == "" || strings.TrimSpace(user["email"]) == "") {
		return errors.New("git.user requires a non-blank name and email")
	}
	for _, names := range [][]string{s.Claude.Skills, s.Codex.Skills} {
		if slices.Equal(names, []string{"*"}) {
			continue
		}
		seen := map[string]bool{}
		for _, name := range names {
			key := strings.ToLower(name)
			if seen[key] || !skillName.MatchString(name) {
				return errors.New("expected unique skill names or ['*']")
			}
			seen[key] = true
		}
	}
	if err := validateShares(s.Share); err != nil {
		return err
	}
	return s.Network.validate()
}

func validImage(name string) bool {
	return imageName.MatchString(name) && !reservedName.MatchString(name)
}

func parse(data []byte) (settings, error) {
	var s settings
	if len(data) > maxConfigBytes {
		return s, errors.New("configuration exceeds 64 KiB")
	}
	if !utf8.Valid(data) {
		return s, invalidYAML
	}
	text := strings.TrimPrefix(string(data), "\ufeff")
	positions := strings.NewReplacer("\r\n", "\n", "\r", "\n", "\u0085", "\n", "\u2028", "\n", "\u2029", "\n").Replace(text)
	var lines [][]rune
	for line := range strings.SplitSeq(positions, "\n") {
		lines = append(lines, []rune(line))
	}
	loader, err := yaml.NewLoader(strings.NewReader(text))
	if err != nil {
		return s, err
	}
	var doc yaml.Node
	err = loader.Load(&doc)
	if err == io.EOF {
		return s, nil
	}
	if err != nil || loader.Load(&yaml.Node{}) != io.EOF || len(doc.Content) != 1 || doc.Content[0].Kind != yaml.MappingNode {
		return s, invalidYAML
	}
	root := doc.Content[0]
	if !literal(root, "", lines) || root.Load(&s, yaml.WithKnownFields()) != nil {
		return settings{}, invalidYAML
	}
	return s, s.validate()
}

// The YAML decoder otherwise coerces numbers into strings and legacy boolean spellings into bools.
func literal(n *yaml.Node, key string, lines [][]rune) bool {
	if n.Anchor != "" || n.Style&yaml.TaggedStyle != 0 || n.Kind == yaml.AliasNode {
		return false
	}
	// A non-specific ! tag is not retained in TaggedStyle.
	if n.Line > 0 && n.Line <= len(lines) && n.Column > 0 && n.Column <= len(lines[n.Line-1]) && lines[n.Line-1][n.Column-1] == '!' {
		return false
	}
	switch n.Kind {
	case yaml.MappingNode:
		seen := map[string]bool{}
		for i := 0; i < len(n.Content); i += 2 {
			k := n.Content[i]
			if k.Kind != yaml.ScalarNode || !literal(k, "", lines) || seen[k.Value] || !literal(n.Content[i+1], k.Value, lines) {
				return false
			}
			seen[k.Value] = true
		}
	case yaml.SequenceNode:
		for _, v := range n.Content {
			if !literal(v, key, lines) {
				return false
			}
		}
	case yaml.ScalarNode:
		switch key {
		case "forward", "reverse":
			return n.ShortTag() == "!!int" && len(n.Value) > 0 && n.Value[0] != '0' && strings.Trim(n.Value, "0123456789") == ""
		case "allow", "deny":
			if n.Value == "" {
				return false
			}
		case "default":
			return n.Value == "allow" || n.Value == "deny"
		case "default_image":
			if !validImage(n.Value) {
				return false
			}
		case "writable", "trust_host_cas", "known_hosts", "forward_agent", "instructions", "rules", "agents", "settings", "sessions":
			return n.ShortTag() == "!!bool" && (n.Value == "true" || n.Value == "false")
		}
		return n.ShortTag() == "!!str" && !strings.ContainsRune(n.Value, 0) && (n.Style != 0 || !ambiguous.MatchString(n.Value))
	default:
		return false
	}
	return true
}
