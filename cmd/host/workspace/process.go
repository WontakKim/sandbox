package workspace

import (
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"

	oci "github.com/opencontainers/image-spec/specs-go/v1"

	"sbx/cmd/host/config"
	"sbx/proto/guest"
	"sbx/proto/host"
)

// selected must come from the pinned, verified image. Admission assigns all IDs.
func (r *request) prepareProcess(selected oci.ImageConfig) (*config.Access, *guest.Process, error) {
	if r.launch == nil || len(selected.Cmd) == 0 || selected.Cmd[0] == "" {
		return nil, nil, errors.New("launch requires a verified image command")
	}
	env := make(map[string]string, len(selected.Env))
	for _, entry := range selected.Env {
		name, value, ok := strings.Cut(entry, "=")
		if !ok || name == "" {
			return nil, nil, errors.New("invalid image environment")
		}
		if name != "SSH_AUTH_SOCK" {
			env[name] = value
		}
	}
	values, err := r.invocationValues(env)
	if err != nil {
		return nil, nil, err
	}
	if err := r.checkWorkspace(); err != nil {
		return nil, nil, err
	}
	access, err := r.plan.Authorize(config.Image{Command: selected.Cmd[0], Environment: env}, values["SSH_AUTH_SOCK"], r.decide)
	if err != nil {
		return nil, nil, err
	}
	_, noColor := values["NO_COLOR"]
	settings, err := r.plan.Process(config.Input{
		Environment: values, ImageEnv: env, XDGConfigHome: values["XDG_CONFIG_HOME"],
		Color: r.launch.Terminal != nil && values["TERM"] != "" && values["TERM"] != "dumb" && !noColor,
	})
	if err != nil {
		return nil, nil, err
	}
	merged := maps.Clone(env)
	maps.Copy(merged, settings.Environment)
	if err := access.CheckEnvironment(merged); err != nil {
		return nil, nil, err
	}
	command := selected.Cmd
	switch r.launch.Command {
	case host.Launch_SHELL:
		command = []string{"/bin/bash"}
	case host.Launch_EXEC:
		command = nil
	}
	return access, &guest.Process{
		Args: slices.Concat(command, r.launch.Args), Environment: merged, GitConfig: settings.GitConfig,
		Terminal: r.launch.Terminal, WorkingDirectory: "/workspace",
	}, nil
}

func (r *request) invocationValues(imageEnv map[string]string) (map[string]string, error) {
	names := r.plan.Imports()
	if r.plan.WantsAgent() {
		names = append(names, "SSH_AUTH_SOCK")
	}
	if r.plan.WantsGit(imageEnv) {
		names = append(names, "XDG_CONFIG_HOME")
	}
	if r.launch.Terminal != nil {
		names = append(names, "TERM", "NO_COLOR")
	}
	if len(names) == 0 {
		return nil, nil
	}
	// Building the image may have outlived the approval for these imports.
	if err := r.checkWorkspace(); err != nil {
		return nil, err
	}
	if err := r.plan.Recheck(); err != nil {
		return nil, err
	}
	slices.Sort(names)
	names = slices.Compact(names)
	event := &host.ExecuteEvent_Environment{Environment: &host.EnvironmentRequest{Names: names}}
	if err := r.execute.Send(&host.ExecuteEvent{Frame: event}); err != nil {
		return nil, err
	}
	frame, err := r.execute.Recv()
	if err != nil {
		return nil, fmt.Errorf("environment was not received: %w", err)
	}
	if frame.GetEnvironment() == nil {
		return nil, errors.New("expected an environment response")
	}
	values := frame.GetEnvironment().Values
	for name, value := range values {
		if _, ok := slices.BinarySearch(names, name); !ok || strings.ContainsRune(value, 0) {
			return nil, errors.New("invalid environment response")
		}
	}
	return values, nil
}
