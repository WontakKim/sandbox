package main

import (
	"context"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"

	"sbx/cmd/host/workspace"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM, syscall.SIGHUP)
	defer stop()
	var project string
	valid := len(os.Args) == 1
	if len(os.Args) == 3 && os.Args[1] == "--workspace" && filepath.IsAbs(os.Args[2]) {
		project, valid = os.Args[2], true
	}
	path, err := os.Executable()
	if err == nil {
		path, err = filepath.EvalSymlinks(path)
	}
	home := os.Getenv("HOME")
	if valid && err == nil && filepath.Base(path) == "sbx-host" && filepath.IsAbs(home) {
		home, err = filepath.EvalSymlinks(home)
	} else {
		home = ""
	}
	if err != nil {
		home = ""
	}
	// Startup alone validates and writes the inherited descriptor. Never
	// forward filesystem or framework diagnostics to the invoking terminal.
	if workspace.Serve(ctx, home, filepath.Dir(path), project, os.NewFile(3, "startup")) != nil {
		os.Exit(1)
	}
}
