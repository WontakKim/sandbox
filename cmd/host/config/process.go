package config

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"unicode/utf8"
)

// Environment contains only requested CLI imports. XDGConfigHome is for Host Git only.
type Input struct {
	Environment, ImageEnv map[string]string
	XDGConfigHome         string
	Color                 bool
}

type Process struct {
	Environment map[string]string
	GitConfig   []byte
}

func (c *Plan) Imports() []string {
	if c.options.Build {
		return nil
	}
	var names []string
	for _, entry := range c.settings.Env {
		if !strings.Contains(entry, "=") {
			names = append(names, entry)
		}
	}
	slices.Sort(names)
	return names
}

func (c *Plan) WantsAgent() bool {
	return !c.options.Build && enabled(c.settings.SSH.ForwardAgent, false)
}

func (c *Plan) useGit(imageEnv map[string]string) bool {
	_, system := imageEnv["GIT_CONFIG_SYSTEM"]
	if c.options.Build || c.Restricted || c.options.NoConfig || system {
		return false
	}
	for _, entry := range c.settings.Env {
		key, _, _ := strings.Cut(entry, "=")
		if key == "GIT_CONFIG_SYSTEM" {
			return false
		}
	}
	return true
}

func (c *Plan) WantsGit(imageEnv map[string]string) bool {
	return c.useGit(imageEnv) && c.settings.Git.User == nil
}

func (c *Plan) Process(in Input) (Process, error) {
	if c.options.Build {
		return Process{}, errors.New("builds do not import process settings")
	}
	if err := c.Recheck(); err != nil {
		return Process{}, err
	}
	env := map[string]string{}
	for _, entry := range c.settings.Env {
		key, value, ok := strings.Cut(entry, "=")
		if !ok {
			value, ok = in.Environment[key]
		}
		if !ok || !utf8.ValidString(value) || strings.ContainsRune(value, 0) {
			source := "~/.sbx/config.yaml"
			if slices.Contains(c.projectEnv, key) {
				source = ".sbx/config.yaml"
			}
			return Process{}, fmt.Errorf("set %s to valid UTF-8 text on the host or remove its import from %s", key, source)
		}
		env[key] = value
	}
	_, term := env["TERM"]
	_, noColor := env["NO_COLOR"]
	if in.Color && !term && !noColor {
		env["TERM"] = "xterm-256color"
	}
	if err := c.checkEnvironment("", env); err != nil {
		return Process{}, err
	}
	result := Process{Environment: env}
	if c.useGit(in.ImageEnv) {
		user := c.settings.Git.User
		if user == nil {
			var err error
			user, err = globalGit(c.project.Home, in.XDGConfigHome)
			if err != nil {
				slog.Warn("Cannot read global Git identity; skipping Git defaults")
				return result, nil
			}
		}
		if len(user) > 0 {
			// System scope leaves guest global and repository settings in control.
			escapes := strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`, "\t", `\t`, "\b", `\b`)
			var config strings.Builder
			config.WriteString("[include]\npath = \"/etc/gitconfig\"\n[user]\n")
			for _, key := range []string{"name", "email"} {
				if value, ok := user[key]; ok {
					fmt.Fprintf(&config, "%s = \"%s\"\n", key, escapes.Replace(value))
				}
			}
			result.GitConfig = []byte(config.String())
		}
	}
	return result, nil
}

func globalGit(home, xdg string) (map[string]string, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	user := map[string]string{}
	for _, key := range []string{"name", "email"} {
		cmd := exec.CommandContext(ctx, "/usr/bin/git", "config", "--global", "--no-includes", "--null", "--get", "user."+key)
		cmd.Dir = "/"
		cmd.Env = []string{"HOME=" + home, "GIT_CONFIG_NOSYSTEM=1"}
		if filepath.IsAbs(xdg) {
			cmd.Env = append(cmd.Env, "XDG_CONFIG_HOME="+xdg)
		}
		data, err := cmd.Output()
		if err != nil {
			if cmd.ProcessState != nil && cmd.ProcessState.ExitCode() == 1 {
				continue
			}
			return nil, err
		}
		value, ok := strings.CutSuffix(string(data), "\x00")
		if !ok || !utf8.ValidString(value) || strings.ContainsRune(value, 0) {
			return nil, errors.New("invalid Git identity")
		}
		user[key] = value
	}
	return user, nil
}
