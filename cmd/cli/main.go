package main

import (
	"context"
	_ "embed"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"google.golang.org/grpc/status"

	"sbx/cmd/cli/client"
	"sbx/cmd/cli/command"
	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

const usageError = 2

//go:embed VERSION
var version string

func main() {
	// Broken output must not bypass terminal restoration or replace an exit status.
	signal.Ignore(syscall.SIGPIPE)
	ctx, signals := terminal.Watch(context.Background())
	code, err := run(ctx, signals, os.Args[1:])
	if sig, ok := context.Cause(ctx).(terminal.Interrupted); ok {
		code, err = 128+int(sig), sig
	}
	if err == client.ErrUserCanceled {
		fmt.Fprintln(os.Stderr, "Canceled.")
	} else if err != nil {
		fmt.Fprintln(os.Stderr, terminal.Style(os.Stderr, "1;31", "Error:"), terminal.Text(status.Convert(err).Message()))
		if code == usageError {
			command.PrintUsage(os.Stderr, os.Args[1:])
		}
	}
	os.Exit(code)
}

func run(ctx context.Context, signals *terminal.Signals, args []string) (int, error) {
	if len(args) == 1 && (args[0] == "--version" || args[0] == "-v") {
		fmt.Println("sbx", strings.TrimSpace(version))
		return 0, nil
	}
	if command.ShowHelp(os.Stdout, args) {
		return 0, nil
	}
	req, err := command.Parse(args)
	if err != nil {
		return usageError, err
	}
	conn, err := client.Connect(ctx, req.Launch.GetWorkspace())
	if err != nil {
		return 1, err
	}
	defer conn.Close()
	peer := host.NewHostClient(conn)
	if req.Launch != nil {
		return client.Execute(ctx, peer, req.Launch, signals)
	}
	if req.Change != nil {
		if err := client.Change(ctx, peer, req.Change); err != nil {
			return 1, err
		}
		return 0, nil
	}
	reply, err := peer.Inspect(ctx, req.Inspect)
	if err != nil {
		return 1, err
	}
	if err := req.Print(os.Stdout, reply); err != nil {
		return 1, err
	}
	return 0, nil
}
