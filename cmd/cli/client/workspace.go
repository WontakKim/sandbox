package client

import (
	"context"
	"fmt"
	"os"
	"strings"
	"time"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

func finishSession(partialLine bool, notices []string, confirmed bool) {
	if partialLine {
		fmt.Fprintln(os.Stderr)
	}
	for _, message := range notices {
		terminal.Notice(os.Stderr, message)
	}
	if confirmed {
		fmt.Fprintln(os.Stderr, "Session ended.")
	}
}

type launchProgress struct {
	terminal.Progress
	workspace bool
	ready     bool
}

func (p *launchProgress) interrupt(ctx context.Context, err error) {
	if !p.workspace {
		interruptBuild(ctx, &p.Progress, err)
		return
	}
	title := "Workspace setup not confirmed"
	if ctx.Err() != nil {
		title = "Workspace setup canceled"
	}
	p.Finish(title, false)
}

func (p *launchProgress) updateWorkspace(w *host.WorkspaceProgress, isolated bool) bool {
	if !p.workspace {
		p.Finish("Build not confirmed", false)
		p.workspace = true
	}
	if w == nil || p.ready || time.Duration(w.ElapsedNanos) < p.Elapsed() {
		return false
	}
	elapsed := time.Duration(w.ElapsedNanos)
	switch w.Phase {
	case host.WorkspaceProgress_FILESYSTEM:
		p.Step("Setting up filesystem", elapsed)
	case host.WorkspaceProgress_PREPARED:
		p.Note("Prepared filesystem", elapsed)
	case host.WorkspaceProgress_REUSED:
		p.Note("Reused cached filesystem", elapsed)
	case host.WorkspaceProgress_STARTING:
		p.Step("Starting workspace", elapsed)
	case host.WorkspaceProgress_STARTED, host.WorkspaceProgress_JOINED:
		if w.Isolated != isolated {
			return false
		}
		p.ready = true
		if w.Phase == host.WorkspaceProgress_JOINED {
			p.Note("Joined running workspace", elapsed)
		}
		p.Note("Network ready", elapsed)
		p.ports("Monitoring forward port", w.Forward, elapsed)
		p.ports("Allowed reverse port", w.Reverse, elapsed)
		label := "Opening session"
		if isolated {
			label = "Opening isolated session"
		}
		p.Step(label, elapsed)
	default:
		return false
	}
	return true
}

func (p *launchProgress) ports(label string, ports []uint32, elapsed time.Duration) {
	if len(ports) == 0 {
		return
	}
	if len(ports) > 1 {
		label += "s"
	}
	values := make([]string, len(ports))
	for i, port := range ports {
		values[i] = fmt.Sprint(port)
	}
	p.Note(label+": "+strings.Join(values, ", "), elapsed)
}
