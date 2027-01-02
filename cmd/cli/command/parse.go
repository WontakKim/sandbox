package command

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"sbx/proto/host"
)

type Request struct {
	Launch  *host.Launch
	Inspect *host.InspectRequest
	Change  *host.Change
	Format  string
	Running bool
}

var (
	imageName     = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	workspaceID   = regexp.MustCompile(`^[0-9a-f]{12,64}$`)
	errUnexpected = errors.New("unexpected argument")
	launchKinds   = map[string]host.Launch_Command{
		"run": host.Launch_RUN, "shell": host.Launch_SHELL, "exec": host.Launch_EXEC,
	}
	views = map[string]host.InspectRequest_View{
		"ls": host.InspectRequest_WORKSPACES, "ps": host.InspectRequest_PROCESSES,
		"images": host.InspectRequest_IMAGES, "cache ls": host.InspectRequest_CACHE,
	}
)

func operationID() string {
	var id [16]byte
	rand.Read(id[:])
	return hex.EncodeToString(id[:])
}

func workspacePath(directory string) (string, error) {
	if directory == "~" || strings.HasPrefix(directory, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		return home + directory[1:], nil
	}
	if filepath.IsAbs(directory) {
		return directory, nil
	}
	cwd, err := os.Getwd()
	if err != nil || directory == "" || directory == "." {
		return cwd, err
	}
	// Let the Host resolve symlinks before interpreting any following "..".
	return cwd + "/" + directory, nil
}

type options struct {
	workspace, image, format                string
	isolated, noConfig, running, all, force bool
	forward, reverse                        []uint32
	args                                    []string
}

func (o *options) parse(verb string, args []string) error {
	_, launch := launchKinds[verb]
	list := verb == "ls" || verb == "ps"
	for len(args) > 0 {
		arg := args[0]
		args = args[1:]
		flag, v, inline := strings.Cut(arg, "=")
		switch {
		case arg == "--":
			o.args = append(o.args, args...)
			return nil
		case !launch && !strings.HasPrefix(arg, "-"):
			o.args = append(o.args, arg)
		case launch && (arg == "-i" || arg == "--isolated"):
			o.isolated = true
		case (launch || verb == "build") && arg == "--no-config":
			o.noConfig = true
		case verb == "stop" && (arg == "-af" || arg == "-fa"):
			o.all, o.force = true, true
		case verb == "stop" && (arg == "-f" || arg == "--force"):
			o.force = true
		case verb == "stop" && (arg == "-a" || arg == "--all"), verb == "cache prune" && arg == "--all":
			o.all = true
		case verb == "ls" && arg == "--running":
			o.running = true
		case list && (arg == "-q" || arg == "--quiet") && o.format == "":
			o.format = "quiet"
		default:
			switch flag {
			case "--image", "-w", "--workspace", "--format", "-f", "--forward", "-r", "--reverse":
			default:
				return errUnexpected
			}
			if !inline && len(args) > 0 && !strings.HasPrefix(args[0], "-") {
				v, args = args[0], args[1:]
			}
			if v == "" {
				return fmt.Errorf("%s requires a value", flag)
			}
			switch {
			case (launch || verb == "ps") && flag == "--image" && o.image == "":
				o.image = v
			case (launch || verb == "build" || verb == "stop") && (flag == "-w" || flag == "--workspace") && o.workspace == "":
				o.workspace = v
			case (list || verb == "images") && flag == "--format" && o.format == "" && (v == "json" || v == "table"):
				o.format = v
			case launch && (flag == "-f" || flag == "--forward" || flag == "-r" || flag == "--reverse"):
				port, err := strconv.ParseUint(v, 10, 16)
				if err != nil || port < 1024 {
					return errors.New("expected a TCP port from 1024 to 65535")
				}
				if flag == "-f" || flag == "--forward" {
					o.forward = append(o.forward, uint32(port))
				} else {
					o.reverse = append(o.reverse, uint32(port))
				}
			default:
				return errUnexpected
			}
		}
	}
	return nil
}

func Parse(args []string) (Request, error) {
	for _, arg := range args {
		if !utf8.ValidString(arg) || strings.ContainsRune(arg, 0) {
			return Request{}, errors.New("arguments must be valid UTF-8 without NUL bytes")
		}
	}
	if len(args) == 0 {
		return Request{}, errors.New("specify a command")
	}
	verb, args := args[0], args[1:]
	if strings.Contains(verb, " ") {
		return Request{}, errors.New("pass each command word as a separate argument")
	}
	if (verb == "cache" || verb == "trust") && len(args) > 0 {
		verb, args = verb+" "+args[0], args[1:]
	}
	kind, launch := launchKinds[verb]
	var o options
	if err := o.parse(verb, args); err != nil {
		if launch && err == errUnexpected {
			return Request{}, fmt.Errorf("%w; use -w for a directory, --image for an image and -- before guest arguments", err)
		}
		return Request{}, err
	}
	var id string
	if !launch && len(o.args) > 0 {
		if len(o.args) > 1 || o.args[0] == "" {
			return Request{}, errUnexpected
		}
		switch verb {
		case "ls", "ps", "stop":
			id = o.args[0]
			if !workspaceID.MatchString(id) {
				return Request{}, errors.New("use a workspace ID from sbx ls or at least 12 lowercase hexadecimal digits of it")
			}
		case "build", "cache remove":
			o.image = o.args[0]
		default:
			return Request{}, errUnexpected
		}
	}
	if o.image != "" && !imageName.MatchString(o.image) && !(verb == "cache remove" && o.image == ".") {
		return Request{}, errors.New("use up to 63 lowercase letters, digits or internal hyphens for the image name")
	}
	if verb == "stop" && (o.all && id != "" || o.workspace != "" && (o.all || id != "")) {
		return Request{}, errors.New("specify at most one of ID, --workspace or --all")
	}
	if launch || verb == "build" || verb == "images" || verb == "trust revoke" || verb == "cache remove" || (verb == "stop" && !o.all && id == "") {
		path, err := workspacePath(o.workspace)
		if err != nil {
			return Request{}, err
		}
		o.workspace = path
	}
	if launch {
		if kind == host.Launch_EXEC && (len(o.args) == 0 || o.args[0] == "") {
			return Request{}, errors.New("use sbx exec -- COMMAND [ARGS...]")
		}
		return Request{Launch: &host.Launch{
			Command: kind, OperationId: operationID(), Workspace: o.workspace,
			Image: o.image, Args: o.args, Isolated: o.isolated, NoConfig: o.noConfig,
			Forward: o.forward, Reverse: o.reverse,
		}}, nil
	}
	if view, ok := views[verb]; ok {
		if o.format == "" {
			o.format = "table"
		}
		return Request{
			Inspect: &host.InspectRequest{View: view, Id: id, Image: o.image, Workspace: o.workspace},
			Format:  o.format, Running: o.running,
		}, nil
	}
	change := &host.Change{OperationId: operationID()}
	switch verb {
	case "build":
		change.Action = &host.Change_Build{Build: &host.Build{Workspace: o.workspace, Image: o.image, NoConfig: o.noConfig}}
	case "stop":
		change.Action = &host.Change_Stop{Stop: &host.Stop{Workspace: o.workspace, Id: id, All: o.all, Force: o.force}}
	case "cache remove":
		if o.image == "" {
			return Request{}, errors.New("specify an image name or . for the current project")
		}
		change.Action = &host.Change_Remove{Remove: &host.RemoveCache{Workspace: o.workspace, Image: o.image}}
	case "cache prune":
		change.Action = &host.Change_Prune{Prune: &host.PruneCache{All: o.all}}
	case "trust revoke":
		change.Action = &host.Change_Revoke{Revoke: &host.RevokeTrust{Workspace: o.workspace}}
	default:
		return Request{}, errors.New("unknown command; use sbx run --image IMAGE to select an image")
	}
	return Request{Change: change}, nil
}
