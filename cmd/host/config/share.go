package config

import (
	"errors"
	"path"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"

	"go.yaml.in/yaml/v4"
)

type share struct {
	Source, Target string
	Writable       bool
}

func (s *share) UnmarshalYAML(n *yaml.Node) error {
	if n.Kind == yaml.ScalarNode {
		s.Source = n.Value
		s.Target = n.Value
		return nil
	}
	var fields struct {
		Source   string
		Target   *string
		Writable bool
	}
	if err := n.Load(&fields, yaml.WithKnownFields()); err != nil {
		return err
	}
	s.Source, s.Target, s.Writable = fields.Source, fields.Source, fields.Writable
	if fields.Target != nil {
		s.Target = *fields.Target
	}
	return nil
}

const guestHome = "/home/sandbox"

var protectedHome = strings.Fields(`.sbx .ssh .agents/skills .claude/skills .claude/CLAUDE.md .claude/rules .claude/agents
.claude/settings.json .claude/settings.local.json .claude/projects .claude/.credentials.json .claude.json
.codex/AGENTS.md .codex/auth.json .codex/sessions .codex/history.jsonl .gitconfig .git-credentials .config/git
.gnupg .aws .netrc .npmrc .docker/config.json .kube/config .config/gh .config/gcloud .profile .bashrc .bash_profile
.bash_login .bash_logout .config/environment.d bin .local/bin .local/lib .cargo/bin`)

func overlaps(a, b string) bool {
	return a == "/" || b == "/" || a == b || strings.HasPrefix(b, a+"/") || strings.HasPrefix(a, b+"/")
}

func validMountPath(p string) bool {
	return utf8.ValidString(p) && !strings.ContainsAny(p, ":,=") &&
		strings.TrimRightFunc(p, unicode.IsSpace) == p &&
		strings.IndexFunc(p, func(r rune) bool { return !unicode.IsPrint(r) }) < 0
}

func validPath(p string) bool {
	return (strings.HasPrefix(p, "~/") || strings.HasPrefix(p, "/")) &&
		p != "/" && path.Clean(p) == p && !strings.ContainsAny(p, "\\$*?[]") && validMountPath(p)
}

func validTarget(p string) bool {
	if p == "/datasets" || p == "/references" || strings.HasPrefix(p, "/mnt/") {
		return true
	}
	relative, ok := strings.CutPrefix(p, guestHome+"/")
	return ok && !slices.ContainsFunc(protectedHome, func(protected string) bool { return overlaps(relative, protected) })
}

func validateShares(shares []share) error {
	var sources, targets []string
	for i := range shares {
		s := &shares[i]
		if !validPath(s.Source) || !validPath(s.Target) {
			return errors.New("share paths must be literal and start with / or ~/")
		}
		if strings.HasPrefix(s.Target, "~/") {
			s.Target = guestHome + s.Target[1:]
		}
		if !validTarget(s.Target) {
			return errors.New("choose an unprotected share target under /mnt or /home/sandbox, or use /datasets or /references")
		}
		sources = append(sources, s.Source+"/")
		targets = append(targets, s.Target+"/")
	}
	for _, paths := range [][]string{sources, targets} {
		slices.Sort(paths)
		for i, p := range paths {
			if i > 0 && strings.HasPrefix(p, paths[i-1]) {
				return errors.New("share sources and targets must not repeat or nest")
			}
		}
	}
	return nil
}
