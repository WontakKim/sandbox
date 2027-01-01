package workspace

import (
	"errors"
	"os"
	"path/filepath"
	"strings"

	"golang.org/x/sys/unix"

	"sbx/cmd/host/config"
	"sbx/cmd/host/image"
	"sbx/cmd/host/network"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/host"
)

type request struct {
	store     *state.Store
	path      string
	workspace state.Workspace
	plan      *config.Plan
	change    host.Host_ChangeServer
	launch    *host.Launch
	execute   host.Host_ExecuteServer
}

func resolveLaunch(home string, store *state.Store, owner state.Workspace, launch *host.Launch, stream host.Host_ExecuteServer) (*request, error) {
	options, err := launchOptions(launch)
	if err != nil {
		return nil, err
	}
	w, err := resolveWorkspace(store, launch.Workspace)
	if err != nil {
		return nil, err
	}
	if w != owner {
		return nil, errors.New("project does not match this workspace")
	}
	if err := ensureSettingsDirectory(w); err != nil {
		return nil, err
	}
	r := &request{store: store, path: launch.Workspace, workspace: w, launch: launch, execute: stream}
	return r.resolve(home, options)
}

func (r *request) policy() network.Policy {
	n := r.plan.Network
	p := network.Policy{Default: n.Default}
	for _, rule := range n.Rules {
		if rule.Allow != "" {
			p.Rules = append(p.Rules, network.Rule{Action: "allow", Address: rule.Allow})
		} else {
			p.Rules = append(p.Rules, network.Rule{Action: "deny", Address: rule.Deny})
		}
	}
	for _, port := range n.Forward {
		p.Forward = append(p.Forward, uint16(port))
	}
	for _, port := range n.Reverse {
		p.Reverse = append(p.Reverse, uint16(port))
	}
	return p
}

func launchOptions(l *host.Launch) (config.Options, error) {
	var options config.Options
	if l.GetOperationId() == "" || len(l.OperationId) > 256 || strings.ContainsRune(l.OperationId, 0) {
		return options, errors.New("invalid launch operation ID")
	}
	switch l.Command {
	case host.Launch_RUN, host.Launch_SHELL:
	case host.Launch_EXEC:
		if len(l.Args) == 0 || l.Args[0] == "" {
			return options, errors.New("exec requires a command")
		}
	default:
		return options, errors.New("unknown launch command")
	}
	for _, arg := range l.Args {
		if strings.ContainsRune(arg, 0) {
			return options, errors.New("arguments cannot contain NUL bytes")
		}
	}
	if l.Terminal != nil && !l.Terminal.IsValid() {
		return options, errors.New("invalid terminal size")
	}
	if l.Image != "" {
		if _, err := image.Reference(l.Image); err != nil {
			return options, errors.New("invalid image name")
		}
	}
	options.Image, options.NoConfig = l.Image, l.NoConfig
	var err error
	options.Forward, err = launchPorts(l.Forward)
	if err != nil {
		return options, err
	}
	options.Reverse, err = launchPorts(l.Reverse)
	return options, err
}

func launchPorts(ports []uint32) ([]int, error) {
	var result []int
	for _, port := range ports {
		if port < 1024 || port > 65535 {
			return nil, errors.New("expected TCP ports from 1024 to 65535")
		}
		result = append(result, int(port))
	}
	return result, nil
}

// Create the read-only mount point relative to the verified project, never a replacement path.
func ensureSettingsDirectory(w state.Workspace) error {
	f, err := os.OpenFile(w.Path, unix.O_DIRECTORY|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || storage.Identity(info) != w.Directory {
		return errors.New("project changed before setup")
	}
	fd := int(f.Fd())
	if err := unix.Mkdirat(fd, ".sbx", 0700); err != nil && err != unix.EEXIST {
		return err
	}
	var st unix.Stat_t
	if unix.Fstatat(fd, ".sbx", &st, unix.AT_SYMLINK_NOFOLLOW) != nil || st.Mode&unix.S_IFMT != unix.S_IFDIR {
		return errors.New("project .sbx must be a real directory")
	}
	return nil
}

func resolveBuild(home string, store *state.Store, build *host.Build, stream host.Host_ChangeServer) (*request, error) {
	if build == nil {
		return nil, errors.New("expected a build request")
	}
	r := &request{store: store, change: stream}
	if build.Image == "" {
		r.path = build.Workspace
		w, err := resolveWorkspace(store, r.path)
		if err != nil {
			return nil, err
		}
		r.workspace = w
	}
	return r.resolve(home, config.Options{Build: true, NoConfig: build.NoConfig, Image: build.Image})
}

func resolveWorkspace(store *state.Store, path string) (state.Workspace, error) {
	if !filepath.IsAbs(path) {
		return state.Workspace{}, errors.New("expected an absolute project path")
	}
	return store.Resolve(path)
}

func (r *request) checkWorkspace() error {
	if r.path == "" {
		return nil
	}
	w, err := r.store.Resolve(r.path)
	if err != nil || w != r.workspace {
		return errors.New("project path changed; verify the directory and retry")
	}
	if r.launch != nil {
		if info, err := os.Lstat(w.Path + "/.sbx"); err != nil || !info.IsDir() {
			return errors.New("project .sbx must be a real directory")
		}
	}
	return nil
}

func (r *request) resolve(home string, options config.Options) (*request, error) {
	w := r.workspace
	project := config.Project{Home: home, Path: w.Path, WorkspaceID: w.ID, Identity: config.Identity(w.Directory)}
	plan, err := project.Resolve(options, r.decide)
	if err != nil {
		return nil, err
	}
	if err := r.checkWorkspace(); err != nil {
		return nil, err
	}
	r.plan = plan
	return r, nil
}
