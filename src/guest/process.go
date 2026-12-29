package main

import (
	"context"
	"strconv"
	"strings"

	api "github.com/containerd/containerd/api/types/task"
)

type identityStamp struct {
	PID       int    `json:"pid"`
	Start     string `json:"start"`
	Namespace string `json:"namespace"`
	Group     string `json:"group"`
}

func startTime(stat string) (string, error) {
	// comm can contain whitespace, newlines and parentheses. Field 22 counts
	// from pid and comm, not the first whitespace-delimited word in comm.
	end := strings.LastIndexByte(stat, ')')
	fields := strings.Fields(stat[end+1:])
	if end < 0 || len(fields) < 20 {
		return "", conflict
	}
	if _, err := strconv.ParseUint(fields[19], 10, 64); err != nil {
		return "", err
	}
	return fields[19], nil
}

func matchesGate(p *api.Process, id string, init, gate identityStamp) bool {
	return p != nil && p.ID == id && p.Terminal && p.Status == api.Status_RUNNING && int(p.Pid) == gate.PID && gate.PID > 1 && gate.PID != init.PID && gate.Namespace == init.Namespace && gate.Group == init.Group
}

type receipt struct {
	Generation string
	Container  string
	State      string
	Stamp      identityStamp
	Closing    bool
	Exit       *int
}

type processGroup interface {
	stop(context.Context) error
	exit(context.Context) (int, error)
	reap(context.Context) error
}

func (r *receipt) clean(ctx context.Context, path string, group processGroup) error {
	if r.State == "clean" {
		return nil
	}
	if r.State != "draining" {
		r.Closing = true
		if err := writeJSON(path, r); err != nil {
			return err
		}
		if err := group.stop(ctx); err != nil {
			return err
		}
		if r.Exit == nil {
			code, err := group.exit(ctx)
			if err != nil {
				return err
			}
			r.Exit = &code
		}
		r.State = "draining"
		if err := writeJSON(path, r); err != nil {
			return err
		}
	}
	if err := group.reap(ctx); err != nil {
		return err
	}
	r.State = "clean"
	return writeJSON(path, r)
}
