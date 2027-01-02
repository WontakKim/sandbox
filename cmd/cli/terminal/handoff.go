package terminal

import (
	"os"

	"golang.org/x/term"

	"sbx/proto/host"
)

func canAnimate(out *os.File) bool {
	switch os.Getenv("TERM") {
	case "", "dumb", "unknown":
		return false
	}
	return term.IsTerminal(int(out.Fd()))
}

func IsInteractive(launch *host.Launch) bool {
	return launch.Terminal != nil && len(launch.Args) == 0 &&
		(launch.Command == host.Launch_RUN || launch.Command == host.Launch_SHELL) && canAnimate(os.Stderr)
}

func ClearForGuest(launch *host.Launch) {
	if !IsInteractive(launch) {
		return
	}
	// A cosmetic write must not abort a running guest or replace its status.
	os.Stderr.WriteString("\x1b[2J\x1b[H")
}
