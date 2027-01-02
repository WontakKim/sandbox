package config

import (
	"errors"
	"net"
	"path"
	"reflect"
	"slices"
	"strings"
	"time"
)

// Image comes from the verified image, including for shell and exec requests.
type Image struct {
	Command     string
	Environment map[string]string
}

type Access struct {
	Mounts []Grant
	Agent  *Source
	plan   *Plan
	image  Image
}

func (g Grant) overlaps(peer Grant) bool {
	a, b := g.Source, peer.Source
	return a.Identity == b.Identity || slices.Contains(a.Route, b.Identity) || slices.Contains(b.Route, a.Identity) || overlaps(a.Path, b.Path)
}

func (a *Access) add(g Grant) error {
	for _, other := range a.Mounts {
		if g.overlaps(other) {
			return errors.New("selected host sources repeat or overlap")
		}
		if !g.Source.Directory && !other.Source.Directory && g.Writable != other.Writable && path.Dir(g.Source.Path) == path.Dir(other.Source.Path) {
			return errors.New("files from one host directory must have the same access")
		}
	}
	if g.Source.Directory && g.Source.Identity != (Identity{}) {
		if err := g.Source.scan(g.Writable); err != nil {
			return err
		}
	}
	a.Mounts = append(a.Mounts, g)
	return nil
}

// CheckEnvironment also applies to the effective per-invocation overrides after imports.
func (a *Access) CheckEnvironment(env map[string]string) error {
	return a.plan.checkEnvironment(a.image.Command, env)
}

func (c *Plan) checkEnvironment(command string, env map[string]string) error {
	if len(c.settings.Share) == 0 {
		return nil
	}
	paths := []string{path.Clean(command)}
	for _, key := range []string{"PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "NODE_PATH"} {
		value, ok := env[key]
		if !ok {
			continue
		}
		switch key {
		case "LD_PRELOAD":
			value = strings.ReplaceAll(value, " ", ":")
		case "LD_LIBRARY_PATH":
			value = strings.ReplaceAll(value, ";", ":")
		}
		for name := range strings.SplitSeq(value, ":") {
			if !path.IsAbs(name) {
				name = "/workspace/" + name
			}
			paths = append(paths, path.Clean(name))
		}
	}
	for _, g := range c.settings.Share {
		for _, p := range paths {
			if p == "/" || overlaps(g.Target, p) {
				return errors.New("share target overlaps the image command or a runtime search path")
			}
		}
	}
	return nil
}

func (c *Plan) captureAccess(image Image, required []Grant) (*Access, error) {
	if c.options.Build || image.Command == "" {
		return nil, errors.New("host mounts require a verified runtime image command")
	}
	if err := c.recheck(required); err != nil {
		return nil, err
	}
	a := &Access{plan: c, image: image}
	if !c.Restricted && !c.options.NoConfig {
		if err := a.managed(); err != nil {
			return nil, err
		}
	}
	for _, entry := range c.settings.Share {
		name := entry.Source
		if strings.HasPrefix(name, "~/") {
			name = c.project.Home + name[1:]
		}
		mode := readOnly
		if entry.Writable {
			mode = writable
		}
		source, err := c.project.source(name, mode)
		if err != nil {
			return nil, unsafeSource
		}
		if err := a.add(Grant{Kind: "share", Name: entry.Source, Source: source, Target: entry.Target, Writable: entry.Writable}); err != nil {
			return nil, err
		}
	}
	if path.Base(image.Command) == "claude" && enabled(c.settings.Claude.Sessions, false) {
		history, err := c.project.history()
		if err != nil {
			return nil, err
		}
		if c.trust.Grants[history.key()] {
			if err := c.project.withTrust(func(fd int, _ record) error { return c.project.historyOwner(fd, history.Source, false) }); err != nil {
				return nil, err
			}
		}
		if err := a.add(history); err != nil {
			return nil, err
		}
	}
	if err := a.CheckEnvironment(image.Environment); err != nil {
		return nil, err
	}
	return a, nil
}

func (c *Plan) Authorize(image Image, agent string, decide Decide) (*Access, error) {
	a, err := c.captureAccess(image, nil)
	if err != nil {
		return nil, err
	}
	if c.WantsAgent() {
		socket, err := c.project.source(agent, agentSocket)
		if err != nil {
			return nil, invalidAgent
		}
		a.Agent = &socket
	}
	if grants := a.grants(); len(grants) > 0 {
		if err := c.approve(grants, decide, a.recheck); err != nil {
			return nil, err
		}
		copy(a.Mounts, grants)
	}
	return a, nil
}

func (a *Access) grants() []Grant {
	if a.Agent == nil {
		return a.Mounts
	}
	return append(slices.Clip(a.Mounts), Grant{Kind: "ssh-socket", Source: *a.Agent})
}

func (a *Access) Recheck() error {
	return a.recheck(a.grants())
}

func (a *Access) recheck(required []Grant) error {
	current, err := a.plan.captureAccess(a.image, required)
	if err != nil {
		return err
	}
	if !reflect.DeepEqual(current.Mounts, a.Mounts) {
		return changed
	}
	if a.Agent != nil {
		if err := a.CheckAgent(); err != nil {
			return err
		}
		conn, err := net.DialTimeout("unix", a.Agent.Path, time.Second)
		if err != nil {
			return invalidAgent
		}
		conn.Close()
		return a.CheckAgent()
	}
	return nil
}

var invalidAgent = errors.New("ssh.forward_agent requires SSH_AUTH_SOCK to name your live Unix socket outside the project")

// CheckAgent verifies the approved route again before forwarding a new connection.
func (a *Access) CheckAgent() error {
	if a.Agent == nil {
		return invalidAgent
	}
	source, err := a.plan.project.source(a.Agent.Path, agentSocket)
	if err != nil || !reflect.DeepEqual(source, *a.Agent) {
		return invalidAgent
	}
	return nil
}
