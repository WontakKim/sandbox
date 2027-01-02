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
	var text strings.Builder
	if review.Initial {
		p.Kind = host.Prompt_PROJECT_TRUST
		if r.change != nil {
			fmt.Fprintf(&text, "Trust project %q and build its .sbx/Containerfile?", review.Path)
		} else {
			fmt.Fprintf(&text, "Open project %q read-write at /workspace, with .sbx read-only.", review.Path)
			if r.launch.Image != "" {
				fmt.Fprintf(&text, " Use image %q.", r.launch.Image)
			}
			if r.launch.NoConfig {
				text.WriteString(`
--no-config skips settings from both global and project files, including
outbound restrictions. This launch also skips automatic Host imports and
the project recipe. The workspace allows outbound connections by default,
subject to built-in exclusions.
The flag does not select a restricted run or bypass trust checks.`)
			}
		}
		if len(review.Grants) > 0 {
			text.WriteString("\nT trusts this project and allows only these defaults now and for future requests from this project:")
			approval = config.ApproveDefaults
		}
	} else {
		fmt.Fprintf(&text, "Project %q requests additional access:", review.Path)
	}
	for _, grant := range review.Grants {
		detail := describeGrant(grant)
		if detail == "" {
			return config.Cancel, errors.New("unrecognized host access request")
		}
		fmt.Fprintf(&text, "\n- %s", detail)
	}
	if !review.Initial {
		text.WriteString("\nAllow this access now and for future requests from this project?")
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
		return "Trust public CA certificates from your Mac for eligible build downloads and in the workspace when enabled."
	case "git":
		return "Use your Mac's Git user name and email as workspace defaults."
	case "ssh-agent":
		return "Look up SSH_AUTH_SOCK on your Mac to request SSH agent forwarding."
	case "ssh-socket":
		return fmt.Sprintf("Let workspace commands list public identities (including comments) and request signatures from the SSH agent at %q on your Mac.", g.Source.Path)
	case "env":
		return fmt.Sprintf("Pass the value of %s from your Mac to workspace commands.", g.Name)
	case "forward":
		return fmt.Sprintf("Forward TCP 127.0.0.1:%s to port %s in the workspace. Any local client on your Mac can connect.", g.Name, g.Name)
	case "reverse":
		return fmt.Sprintf("Let the workspace reach TCP 127.0.0.1:%s on your Mac via host.sbx:%s.", g.Name, g.Name)
	case "allow":
		if g.Name == "*" {
			return "Allow outbound IPv4 connections from the workspace by default, subject to built-in exclusions."
		}
		return fmt.Sprintf("Allow outbound IPv4 traffic from the workspace to %s, subject to network safety limits.", g.Name)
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
	action := "Share"
	if g.Kind == "claude.sessions" {
		kind = "project history directory"
		if g.Source.Identity == (config.Identity{}) {
			action = "Create and share"
		}
	}
	detail := fmt.Sprintf("%s %s %s %s at %q.", action, mode, kind, source, g.Target)
	if g.Writable {
		detail += " Changes persist on your Mac."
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
