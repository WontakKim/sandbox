package terminal

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"

	"golang.org/x/sys/unix"
	"golang.org/x/term"

	"sbx/proto/host"
)

func Decide(ctx context.Context, p *host.Prompt, canRestrict bool) (*host.Decision, error) {
	decision := &host.Decision{PromptId: p.Id, Choice: host.Decision_CANCEL}
	if !p.IsValidReply(decision) || strings.TrimSpace(p.Text) == "" {
		return nil, errors.New("invalid approval request from sbx-host")
	}
	if !term.IsTerminal(int(os.Stdin.Fd())) || !term.IsTerminal(int(os.Stderr.Fd())) {
		return nil, errors.New("approval requires input and stderr on a terminal; run sbx interactively")
	}
	question := " [y/N] "
	if p.Kind == host.Prompt_PROJECT_TRUST {
		question = `
Review .sbx/config.yaml, .sbx/Containerfile and its COPY inputs before you
trust this project. Trust lets sbx use project settings and automatically
rebuild after future changes to build inputs without asking again.
Builds can use the network even if workspace rules block outbound connections.
Commands can edit project files on your Mac, including files later used in
builds. New host access requires separate approval.
`
		if canRestrict {
			question += `
A restricted run skips global and project settings, automatic Host imports
and the project recipe. Project files stay writable. With no configured
network rules, sbx allows outbound connections by default, subject to
built-in exclusions.
[T]rust project and allow any access listed for T, [R]estricted run or [C]ancel (default): `
		} else {
			question += "[T]rust project or [C]ancel (default): "
		}
	}
	lines := strings.Split(p.Text, "\n")
	for i, line := range lines {
		lines[i] = Text(line)
	}
	if _, err := fmt.Fprint(os.Stderr, strings.Join(lines, "\n"), question); err != nil {
		return nil, fmt.Errorf("cannot display approval request: %w", err)
	}
	// Read at most one canonical line. Never buffer input intended for the guest.
	var line [64]byte
	for {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		ready, err := pollInput()
		if err != nil {
			return nil, err
		}
		if !ready {
			continue
		}
		n, err := unix.Read(int(os.Stdin.Fd()), line[:])
		if err == unix.EINTR || err == unix.EAGAIN {
			continue
		}
		if err != nil {
			return nil, err
		}
		switch strings.ToLower(string(line[:n])) {
		case "t\n", "trust\n":
			decision.Choice = host.Decision_TRUST
		case "r\n", "restricted\n":
			if canRestrict {
				decision.Choice = host.Decision_RESTRICT
			}
		case "y\n", "yes\n":
			decision.Choice = host.Decision_APPROVE
		}
		if !p.IsValidReply(decision) {
			decision.Choice = host.Decision_CANCEL
		}
		return decision, nil
	}
}

// Bound the wait so a cancelled RPC can release the terminal without input.
func pollInput() (bool, error) {
	poll := []unix.PollFd{{Fd: int32(os.Stdin.Fd()), Events: unix.POLLIN}}
	n, err := unix.Poll(poll, 50)
	if err == unix.EINTR {
		return false, nil
	}
	return n > 0, err
}
