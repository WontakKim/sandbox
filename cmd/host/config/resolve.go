package config

import (
	"cmp"
	"errors"
	"slices"
	"strings"
)

type Options struct {
	Build, NoConfig  bool
	Image            string
	Forward, Reverse []int
}

func inherit[T any](override, base []T) []T {
	if override != nil {
		return override
	}
	return base
}

func merge(base, s settings, o Options) (settings, error) {
	if o.Image != "" && !validImage(o.Image) {
		return settings{}, errors.New("invalid image name")
	}
	s.DefaultImage = cmp.Or(o.Image, s.DefaultImage, base.DefaultImage, "ubuntu")
	s.TrustHostCAs = cmp.Or(s.TrustHostCAs, base.TrustHostCAs)
	s.Share = inherit(s.Share, base.Share)
	s.SSH.KnownHosts = cmp.Or(s.SSH.KnownHosts, base.SSH.KnownHosts)
	s.SSH.ForwardAgent = cmp.Or(s.SSH.ForwardAgent, base.SSH.ForwardAgent)
	s.Claude.Instructions = cmp.Or(s.Claude.Instructions, base.Claude.Instructions)
	s.Claude.Rules = cmp.Or(s.Claude.Rules, base.Claude.Rules)
	s.Claude.Agents = cmp.Or(s.Claude.Agents, base.Claude.Agents)
	s.Claude.Settings = cmp.Or(s.Claude.Settings, base.Claude.Settings)
	s.Claude.Sessions = cmp.Or(s.Claude.Sessions, base.Claude.Sessions)
	s.Claude.Skills = inherit(s.Claude.Skills, base.Claude.Skills)
	s.Codex.Instructions = cmp.Or(s.Codex.Instructions, base.Codex.Instructions)
	s.Codex.Skills = inherit(s.Codex.Skills, base.Codex.Skills)
	if s.Git.User == nil {
		s.Git.User = base.Git.User
	}
	if s.Env == nil || len(s.Env) > 0 {
		keys := map[string]bool{}
		for _, entry := range s.Env {
			k, _, _ := strings.Cut(entry, "=")
			keys[k] = true
		}
		for _, entry := range base.Env {
			k, _, _ := strings.Cut(entry, "=")
			if !keys[k] {
				s.Env = append(s.Env, entry)
			}
		}
	}
	n := &s.Network
	n.Default = cmp.Or(n.Default, base.Network.Default, "allow")
	n.Rules = inherit(n.Rules, base.Network.Rules)
	n.Forward = inherit(n.Forward, base.Network.Forward)
	n.Reverse = inherit(n.Reverse, base.Network.Reverse)
	if len(o.Forward) > 0 {
		n.Forward = slices.Clone(o.Forward)
	}
	if len(o.Reverse) > 0 {
		n.Reverse = slices.Clone(o.Reverse)
	}
	return s, n.validate()
}
