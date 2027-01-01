package config

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"

	"golang.org/x/sys/unix"
)

var historyPunctuation = regexp.MustCompile(`[^A-Za-z0-9]`)
var unsafeHistory = errors.New("claude.sessions requires a safe, writable history directory for this project only")

func (p Project) history() (Grant, error) {
	// Longer and non-ASCII project keys do not use the verified literal mapping.
	if len(p.Path) > 200 || strings.IndexFunc(p.Path, func(r rune) bool { return r < 32 || r > 126 }) >= 0 {
		return Grant{}, errors.New("claude.sessions requires a printable ASCII project path of at most 200 characters")
	}
	name := p.Home + "/.claude/projects/" + historyPunctuation.ReplaceAllString(p.Path, "-")
	g := Grant{Kind: "claude.sessions", Writable: true, Target: guestHome + "/.claude/projects/-workspace"}
	source, err := p.source(name, writable)
	if err == unix.ENOENT {
		g.Source = Source{Path: name, Literal: name, Directory: true}
		return g, nil
	}
	if err != nil || !source.Directory {
		return Grant{}, unsafeHistory
	}
	g.Source = source
	if err := p.checkHistory(source); err != nil {
		return Grant{}, err
	}
	return g, nil
}

// A conflicting cwd can disprove ownership, but neither a missing nor matching cwd proves it.
func (p Project) checkHistory(s Source) error {
	fd, st, err := directory(s.Path, true)
	if err != nil {
		return unsafeHistory
	}
	dir := os.NewFile(uintptr(fd), "history")
	defer dir.Close()
	if id(st) != s.Identity {
		return changed
	}
	names, err := dir.Readdirnames(-1)
	if err != nil {
		return unsafeHistory
	}
	for _, name := range names {
		if !strings.HasSuffix(name, ".jsonl") {
			continue
		}
		info, err := entry(fd, name)
		if err != nil || !regular(info) {
			return unsafeHistory
		}
		child, err := unix.Openat(fd, name, unix.O_RDONLY|unix.O_NOFOLLOW|unix.O_NONBLOCK|unix.O_CLOEXEC, 0)
		if err != nil {
			return unsafeHistory
		}
		var actual unix.Stat_t
		if unix.Fstat(child, &actual) != nil || !unchanged(actual, info) {
			unix.Close(child)
			return changed
		}
		file := os.NewFile(uintptr(child), "transcript")
		data, err := io.ReadAll(io.LimitReader(file, 64<<10))
		file.Close()
		if err != nil {
			return unsafeHistory
		}
		for line := range bytes.SplitSeq(data, []byte("\n")) {
			var record map[string]any
			if json.Unmarshal(line, &record) != nil {
				continue
			}
			if cwd, ok := record["cwd"]; ok && cwd != "/workspace" && cwd != p.Path {
				return unsafeHistory
			}
		}
	}
	return nil
}

func (p Project) historyOwner(dir int, s Source, create bool) error {
	key := filepath.Base(s.Path)
	name := fmt.Sprintf("history-%x.json", sha256.Sum256([]byte(strings.ToLower(key))))
	data, _, err := readFileAt(dir, name, 4096, true)
	if err == unix.ENOENT && create {
		return writeRecord(dir, name, p)
	}
	var owner Project
	if err != nil || json.Unmarshal(data, &owner) != nil || owner != p {
		return unsafeHistory
	}
	return nil
}

// Called under the trust lock only after the whole access request is approved.
func (p Project) bindHistory(dir int, s Source) (Source, error) {
	if err := p.historyOwner(dir, s, true); err != nil {
		return Source{}, err
	}
	key := filepath.Base(s.Path)
	if s.Identity == (Identity{}) {
		parent, _, err := directory(p.Home, true)
		if err != nil {
			return Source{}, unsafeHistory
		}
		defer unix.Close(parent)
		path := p.Home
		for _, part := range []string{".claude", "projects", key} {
			path += "/" + part
			child, info, err := privateChild(parent, path, part == key)
			if err != nil {
				return Source{}, unsafeHistory
			}
			defer unix.Close(child)
			if id(info) == p.Identity {
				return Source{}, unsafeHistory
			}
			parent = child
		}
		s, err = p.source(path, writable)
		if err != nil || !s.Directory || s.scan(true) != nil {
			return Source{}, unsafeHistory
		}
	}
	return s, nil
}
