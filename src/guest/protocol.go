package main

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
)

const maxRequest = 1 << 20

var (
	token   = regexp.MustCompile(`^[0-9a-f]{32}$`)
	envName = regexp.MustCompile(`^[A-Za-z_][A-Za-z_0-9]*$`)
	invalid = errors.New("invalid workspace request")
)

type share struct {
	Destination string `json:"destination"`
	Kind        string `json:"kind"`
	Writable    bool   `json:"writable"`
}

type imageIdentity struct {
	Index    string   `json:"index"`
	Manifest string   `json:"manifest"`
	Layers   []string `json:"layers"`
	Command  []string `json:"command"`
}

type request struct {
	Action     string            `json:"action"`
	Seed       bool              `json:"seed"`
	Generation string            `json:"generation"`
	Container  string            `json:"container"`
	Process    string            `json:"process"`
	Slot       string            `json:"slot"`
	Identity   imageIdentity     `json:"identity"`
	Create     bool              `json:"create"`
	Prepared   bool              `json:"prepared"`
	Previous   map[string]string `json:"previous"`
	Mounts     []share           `json:"mounts"`
	SSH        bool              `json:"ssh"`
	Args       []string          `json:"args"`
	Env        map[string]string `json:"env"`
}

func canInvoke(action string, seed bool) bool {
	if seed {
		return action == "prepare-image" || action == "inventory" || action == "shutdown"
	}
	return action != "prepare-image"
}

func readOperation(dir, operation, generation string) (request, error) {
	var r request
	if !token.MatchString(operation) || !token.MatchString(generation) {
		return r, invalid
	}
	path := filepath.Join(dir, operation+".json")
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return r, err
	}
	defer file.Close()
	if err := os.Remove(path); err != nil {
		return r, err
	}
	info, err := file.Stat()
	if err != nil {
		return r, err
	}
	stat := info.Sys().(*syscall.Stat_t)
	if !info.Mode().IsRegular() || info.Mode().Perm() != 0600 || stat.Uid != uint32(os.Geteuid()) || stat.Nlink != 0 || info.Size() > maxRequest {
		return r, invalid
	}
	d := json.NewDecoder(io.LimitReader(file, maxRequest+1))
	d.DisallowUnknownFields()
	if d.Decode(&r) != nil || d.Decode(new(any)) != io.EOF || r.Generation != generation {
		return r, invalid
	}
	if r.Seed && (r.Action != "bootstrap" || len(r.Mounts) != 0 || r.SSH) {
		return r, invalid
	}
	if r.Prepared && (r.Action != "ensure" || !r.Create || len(r.Previous) != 0) {
		return r, invalid
	}
	if r.Prepared || r.Action == "prepare-image" {
		if _, err := r.Identity.chainID(); err != nil {
			return r, err
		}
	}
	switch r.Action {
	case "bootstrap", "inventory", "shutdown":
		return r, nil
	case "prepare-image":
		if r.Container != "" || r.Process != "" || r.Slot != "" || r.Create || r.Previous != nil ||
			len(r.Mounts) != 0 || r.SSH || r.Args != nil || r.Env != nil {
			return r, invalid
		}
		return r, nil
	case "ensure":
		if !token.MatchString(r.Slot) || !r.Create || r.Previous == nil || len(r.Previous) != 0 {
			return r, invalid
		}
	case "retire":
	case "prepare", "release", "status", "clean":
		if !token.MatchString(r.Process) || r.Process == r.Container {
			return r, invalid
		}
		if r.Action == "prepare" {
			if len(r.Args) == 0 || r.Args[0] == "" {
				return r, invalid
			}
			for _, arg := range r.Args {
				if strings.ContainsRune(arg, 0) {
					return r, invalid
				}
			}
			for k, v := range r.Env {
				if !envName.MatchString(k) || k == "HOME" || k == "PATH" || k == "SSH_AUTH_SOCK" || strings.ContainsRune(v, 0) {
					return r, invalid
				}
			}
		}
	default:
		return r, invalid
	}
	if !token.MatchString(r.Container) {
		return r, invalid
	}
	return r, nil
}
