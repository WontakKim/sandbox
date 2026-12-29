package main

import (
	"context"
	"errors"
	"os"
	"strconv"
	"strings"
	"syscall"
)

func waitEvent(ctx context.Context, dir, event string) error {
	for {
		data, err := os.ReadFile(dir + "/cgroup.events")
		if err != nil {
			return err
		}
		if strings.Contains("\n"+string(data), "\n"+event+"\n") {
			return nil
		}
		if err := pause(ctx); err != nil {
			return err
		}
	}
}

// The caller has frozen the group and blocked entry. Retain the pre-kill
// membership if an interrupted cleanup resumes after cgroup.procs is empty.
func saveMembers(proc, dir, journal string) error {
	members := map[string]string{}
	if err := readJSON(journal, &members); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	data, err := os.ReadFile(dir + "/cgroup.procs")
	if err != nil {
		return err
	}
	for _, pid := range strings.Fields(string(data)) {
		stat, err := os.ReadFile(proc + "/" + pid + "/stat")
		if err != nil {
			return err
		}
		members[pid], err = startTime(string(stat))
		if err != nil {
			return err
		}
	}
	return writeJSON(journal, members)
}

func verifyReaped(ctx context.Context, proc, dir, journal string) error {
	if err := waitEvent(ctx, dir, "populated 0"); err != nil {
		return err
	}
	pids, err := os.ReadFile(dir + "/cgroup.procs")
	if err != nil || len(pids) != 0 {
		return conflict
	}
	var members map[string]string
	if err := readJSON(journal, &members); err != nil {
		return err
	}
	for pid, start := range members {
		for {
			data, err := os.ReadFile(proc + "/" + pid + "/stat")
			if errors.Is(err, os.ErrNotExist) {
				break
			}
			if err != nil {
				return err
			}
			now, err := startTime(string(data))
			if err != nil {
				return err
			}
			if now != start {
				break
			}
			if err := pause(ctx); err != nil {
				return err
			}
		}
	}
	// cgroup v2 excludes zombies from cgroup.procs and populated. A child
	// already dead at freeze time is attributable only while the group exists.
	entries, err := os.ReadDir(proc)
	if err != nil {
		return err
	}
	membership := "0::" + strings.TrimPrefix(dir, "/sys/fs/cgroup") + "\n"
	for _, entry := range entries {
		if _, err := strconv.Atoi(entry.Name()); err != nil {
			continue
		}
		for {
			data, err := os.ReadFile(proc + "/" + entry.Name() + "/cgroup")
			if errors.Is(err, os.ErrNotExist) || errors.Is(err, syscall.ESRCH) {
				break
			}
			if err != nil {
				return err
			}
			if string(data) != membership {
				break
			}
			if err := pause(ctx); err != nil {
				return err
			}
		}
	}
	return nil
}
