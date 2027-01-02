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
	key := func(label string) string { return Style(os.Stderr, "1;36", label) }
	heading := ""
	question := " " + key("[y/N]") + " "
	switch p.Kind {
	case host.Prompt_HOST_ACCESS:
		heading = Style(os.Stderr, "1;33", "◆ Additional access") + "  "
	case host.Prompt_PROJECT_TRUST:
		heading = Style(os.Stderr, "1;33", "◆ Trust this project?") + "  "
		question = "\n  " + key("[T]") + "rust"
		if canRestrict {
			question += " + approve any listed defaults  " + key("[R]") + "estricted once"
		}
		question += "  " + key("[C]") + "ancel (Enter): "
	}
	// Host prompts already quote individual paths. Keep those delimiters and
	// literal backslashes while escaping any terminal controls in the message.
	literal := strings.NewReplacer(`\\`, `\`, `\"`, `"`)
	lines := strings.Split(p.Text, "\n")
	for i, line := range lines {
		lines[i] = literal.Replace(Text(line))
	}
	if _, err := fmt.Fprint(os.Stderr, heading, strings.Join(lines, "\n"), question); err != nil {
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
