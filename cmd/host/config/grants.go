package config

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strconv"
	"strings"
)

// A Grant describes access, never environment values, certificate bytes or file contents.
type Grant struct {
	Kind, Name string
	Source     Source
	Target     string
	Writable   bool
}

func (c *Plan) requested() []Grant {
	var result []Grant
	if c.TrustHostCAs {
		result = append(result, Grant{Kind: "host-cas"})
	}
	if c.options.Build {
		return result
	}
	if c.WantsAgent() {
		result = append(result, Grant{Kind: "ssh-agent"})
	}
	if c.WantsGit(nil) {
		result = append(result, Grant{Kind: "git"})
	}
	for _, entry := range c.settings.Env {
		key, _, assigned := strings.Cut(entry, "=")
		if !assigned {
			result = append(result, Grant{Kind: "env", Name: key})
		}
	}
	n := c.Network
	for _, port := range n.Forward {
		result = append(result, Grant{Kind: "forward", Name: strconv.Itoa(port)})
	}
	for _, port := range n.Reverse {
		result = append(result, Grant{Kind: "reverse", Name: strconv.Itoa(port)})
	}
	if c.options.NoConfig {
		return result
	}
	if n.Default == "allow" {
		var scope strings.Builder
		scope.WriteString("*")
		for _, rule := range n.Rules {
			if rule.Deny != "" {
				scope.WriteString(" except " + rule.Deny)
			}
		}
		result = append(result, Grant{Kind: "allow", Name: scope.String()})
	} else {
		for _, rule := range n.Rules {
			if rule.Allow != "" {
				result = append(result, Grant{Kind: "allow", Name: rule.Allow})
			}
		}
	}
	return result
}

func (g Grant) key() string {
	data, _ := json.Marshal(g)
	digest := sha256.Sum256(data)
	return hex.EncodeToString(digest[:])
}

func (r record) covers(grants []Grant) bool {
	for _, g := range grants {
		if !r.Grants[g.key()] {
			return false
		}
	}
	return true
}

func (c *Plan) approve(grants []Grant, decide Decide, recheck func([]Grant) error) error {
	var added, inherited []Grant
	for _, g := range grants {
		if c.trust.Grants[g.key()] {
			inherited = append(inherited, g)
		} else {
			added = append(added, g)
		}
	}
	if len(added) > 0 {
		if _, err := decide.ask(Review{Path: c.project.Path, Grants: added}); err != nil {
			return err
		}
	}
	if err := recheck(inherited); err != nil {
		return err
	}
	if c.trust.Trusted && len(added) == 0 {
		return nil
	}
	return c.saveGrants(grants, inherited)
}

func (c *Plan) saveGrants(grants, inherited []Grant) error {
	return c.project.withTrust(func(fd int, current record) error {
		// The prompt covered only the additions, not any permissions withdrawn during review.
		if !current.matches(c.trust) || !current.covers(inherited) {
			return changed
		}
		if !current.Trusted {
			current = record{Project: c.project, Epoch: rand.Text(), Trusted: true, Grants: map[string]bool{}, directory: current.directory}
		}
		for i, g := range grants {
			if g.Kind == "claude.sessions" {
				source, err := c.project.bindHistory(fd, g.Source)
				if err != nil {
					return err
				}
				g.Source = source
				grants[i] = g
			}
			current.Grants[g.key()] = true
			if g.Writable {
				g.Writable = false
				current.Grants[g.key()] = true
			}
		}
		if err := writeRecord(fd, c.project.WorkspaceID+".json", current); err != nil {
			return err
		}
		c.trust = current
		return nil
	})
}
