package terminal

import (
	"os"

	"golang.org/x/term"

	"sbx/proto/host"
)

func ClearForGuest(launch *host.Launch) {
	if launch.Terminal == nil || len(launch.Args) != 0 {
		return
	}
	if launch.Command != host.Launch_RUN && launch.Command != host.Launch_SHELL {
		return
	}
	switch os.Getenv("TERM") {
	case "", "dumb", "unknown":
		return
	}
	if !term.IsTerminal(int(os.Stderr.Fd())) {
		return
	}
	// A cosmetic write must not abort a running guest or replace its status.
	os.Stderr.WriteString("\x1b[2J\x1b[H")
}
