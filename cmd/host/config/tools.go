package config

import (
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path"
	"slices"

	"golang.org/x/sys/unix"
)

func (a *Access) managed() error {
	s := a.plan.settings
	type item struct {
		kind, name string
		directory  bool
		setting    *bool
	}
	inputs := []item{{"ssh.known_hosts", ".ssh/known_hosts", false, s.SSH.KnownHosts}}
	var skills []string
	var root string
	switch path.Base(a.image.Command) {
	case "claude":
		inputs = append(inputs,
			item{"claude.instructions", ".claude/CLAUDE.md", false, s.Claude.Instructions},
			item{"claude.rules", ".claude/rules", true, s.Claude.Rules},
			item{"claude.agents", ".claude/agents", true, s.Claude.Agents},
			item{"claude.settings", ".claude/settings.json", false, s.Claude.Settings},
		)
		root, skills = ".claude/skills", s.Claude.Skills
	case "codex":
		inputs = append(inputs, item{"codex.instructions", ".codex/AGENTS.md", false, s.Codex.Instructions})
		root, skills = ".agents/skills", s.Codex.Skills
	}
	p := a.plan.project
	for _, i := range inputs {
		if !enabled(i.setting, i.kind != "claude.settings") {
			continue
		}
		source, err := p.source(p.Home+"/"+i.name, readOnly)
		if err == unix.ENOENT && i.setting == nil {
			continue
		}
		if err != nil || source.Directory != i.directory {
			return fmt.Errorf("%s requires a safe ~/%s", i.kind, i.name)
		}
		if err := a.add(Grant{Kind: i.kind, Source: source, Target: guestHome + "/" + i.name}); err != nil {
			return err
		}
	}
	if root == "" || skills != nil && len(skills) == 0 {
		return nil
	}
	return a.skills(root, skills)
}

func (a *Access) skills(root string, selected []string) error {
	p := a.plan.project
	logical := p.Home + "/" + root
	parent, err := p.source(logical, readOnly)
	if err == unix.ENOENT && selected == nil {
		return nil
	}
	if err != nil || !parent.Directory {
		return fmt.Errorf("cannot verify ~/%s", root)
	}
	fd, st, err := directory(parent.Path, true)
	if err != nil {
		return unsafeSource
	}
	dir := os.NewFile(uintptr(fd), "skills")
	defer dir.Close()
	if id(st) != parent.Identity {
		return changed
	}
	names, err := dir.Readdirnames(-1)
	if err != nil {
		return unsafeSource
	}
	discover := selected == nil || slices.Equal(selected, []string{"*"})
	if !discover {
		for _, name := range selected {
			if !slices.Contains(names, name) {
				return errors.New("a named skill is missing")
			}
		}
		names = slices.Clone(selected)
	}
	slices.Sort(names)
	found := false
	for _, name := range names {
		info, err := entry(fd, name)
		if err != nil {
			return changed
		}
		if discover && info.Mode&unix.S_IFMT == unix.S_IFREG {
			continue
		}
		skill, err := p.source(logical+"/"+name, readOnly)
		if err == nil {
			if !skill.Directory || !slices.Contains(skill.Route, parent.Identity) {
				return unsafeSource
			}
			marker, markerErr := p.source(skill.Path+"/SKILL.md", skillMarker)
			if marker.Directory {
				return unsafeSource
			}
			err = markerErr
		}
		if discover && err == broken {
			slog.Warn("Skipping a skill with a broken symbolic link")
			continue
		}
		if discover && err == unix.ENOENT {
			continue
		}
		if err != nil || !skillName.MatchString(name) {
			return errors.New("expected a safe skill directory with SKILL.md")
		}
		if err := a.add(Grant{Kind: "skill", Name: name, Source: skill, Target: guestHome + "/" + root + "/" + name}); err != nil {
			return err
		}
		found = true
	}
	var after unix.Stat_t
	if unix.Fstat(fd, &after) != nil || !unchanged(st, after) {
		return changed
	}
	if !found && selected != nil {
		return fmt.Errorf("no usable skills in ~/%s", root)
	}
	return nil
}
