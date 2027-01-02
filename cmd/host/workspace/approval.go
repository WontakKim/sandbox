package workspace

import (
	"crypto/rand"
	"errors"
	"fmt"
	"strings"

	"sbx/cmd/host/config"
	"sbx/proto/host"
)

func (r *request) decide(review config.Review) (config.Decision, error) {
	p := &host.Prompt{Id: rand.Text(), Kind: host.Prompt_HOST_ACCESS}
	approval := config.Approve
	indent := "\n  "
	var text strings.Builder
	fmt.Fprintf(&text, "%q", review.Path)
	if review.Initial {
		p.Kind = host.Prompt_PROJECT_TRUST
		if r.change != nil {
			text.WriteString("\n  Build .sbx/Containerfile now. On future launches:")
		} else if r.launch.Image != "" {
			fmt.Fprintf(&text, "\n  Image: %q", r.launch.Image)
		}
		text.WriteString(`
  Mac project → /workspace: read-write. Root .sbx (build context): read-only.
  Changes to files or .git can affect future builds. Review .sbx/config.yaml,
  .sbx/Containerfile and COPY inputs before trusting. T covers future changes
  to project settings and automatic rebuilds on input changes without asking.
  Builds can go online despite workspace rules. Other access: separate approval.`)
		if len(review.Grants) > 0 {
			text.WriteString("\n  T trusts this project and approves these defaults now and for future runs:")
			indent = "\n    "
			approval = config.ApproveDefaults
		}
	}
	for _, grant := range review.Grants {
		detail := describeGrant(grant)
		if detail == "" {
			return config.Cancel, errors.New("unrecognized host access request")
		}
		text.WriteString(indent)
		text.WriteString(detail)
	}
	canRestrict := r.launch != nil && len(r.launch.Forward) == 0 && len(r.launch.Reverse) == 0
	switch {
	case !review.Initial:
		text.WriteString("\n  Allow this access now and for future requests from this project?")
	case r.launch.GetNoConfig():
		text.WriteString(`
  --no-config skips global and project settings (including outbound limits),
  automatic Mac imports and the project recipe. Outbound IPv4 is allowed
  by default with built-in exclusions.
  This is not a restricted run. Trust checks still apply.
  T trusts future configured runs too.`)
		if canRestrict {
			text.WriteString(" R skips the same items without trust.")
		}
	case canRestrict:
		text.WriteString(`
  R skips global and project settings, automatic Mac imports and the recipe.
    Project stays writable. Outbound allowed by default (built-in exclusions).`)
	}
	p.Text = text.String()
	d, err := r.prompt(p)
	if err != nil {
		return config.Cancel, fmt.Errorf("approval was not received: %w", err)
	}
	if !p.IsValidReply(d) {
		return config.Cancel, errors.New("invalid approval response")
	}
	if err := r.checkWorkspace(); err != nil {
		return config.Cancel, err
	}
	switch d.Choice {
	case host.Decision_TRUST, host.Decision_APPROVE:
		return approval, nil
	case host.Decision_RESTRICT:
		return config.Restrict, nil
	default:
		return config.Cancel, nil
	}
}

func describeGrant(g config.Grant) string {
	switch g.Kind {
	case "host-cas":
		return "Trust public Mac CA roots for eligible build downloads and workspace use."
	case "git":
		return "Use your Mac's Git name and email as workspace defaults."
	case "ssh-agent":
		return "Look up SSH_AUTH_SOCK on your Mac to request SSH agent forwarding."
	case "ssh-socket":
		return fmt.Sprintf(`Mac SSH agent: %q
    Workspace commands can list public identities (including comments)
    and request signatures.`, g.Source.Path)
	case "env":
		return fmt.Sprintf("Pass Mac environment variable %s to workspace commands.", g.Name)
	case "forward":
		return fmt.Sprintf("TCP  Mac 127.0.0.1:%s → workspace port %s (any local Mac client)", g.Name, g.Name)
	case "reverse":
		return fmt.Sprintf("TCP  workspace host.sbx:%s → Mac 127.0.0.1:%s", g.Name, g.Name)
	case "allow":
		if g.Name == "*" {
			return "Allow outbound IPv4 by default, subject to built-in exclusions."
		}
		return fmt.Sprintf("Allow outbound IPv4: %s (built-in exclusions apply).", g.Name)
	}
	if g.Target == "" || g.Source.Path == "" {
		return ""
	}
	mode, kind := "read-only", "file"
	if g.Writable {
		mode = "read-write"
	}
	if g.Source.Directory {
		kind = "directory"
	}
	source := fmt.Sprintf("%q", g.Source.Path)
	if g.Source.Literal != g.Source.Path {
		source += fmt.Sprintf(" (via %q)", g.Source.Literal)
	}
	prefix := ""
	if g.Kind == "claude.sessions" {
		kind = "project history directory"
		if g.Source.Identity == (config.Identity{}) {
			prefix = "Create and share "
		}
	}
	detail := fmt.Sprintf("%sMac %s %s %s → %q", prefix, mode, kind, source, g.Target)
	if g.Writable {
		detail += "\n    Changes persist on your Mac."
	}
	return detail
}

func (r *request) prompt(p *host.Prompt) (*host.Decision, error) {
	if r.change != nil {
		if err := r.change.Send(&host.ChangeEvent{Frame: &host.ChangeEvent_Prompt{Prompt: p}}); err != nil {
			return nil, err
		}
		frame, err := r.change.Recv()
		return frame.GetDecision(), err
	}
	if err := r.execute.Send(&host.ExecuteEvent{Frame: &host.ExecuteEvent_Prompt{Prompt: p}}); err != nil {
		return nil, err
	}
	frame, err := r.execute.Recv()
	return frame.GetDecision(), err
}
