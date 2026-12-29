package main

import (
	"errors"
	"path"
	"slices"
	"strings"
)

const (
	dataMount   = "/run/sbx-data"
	workspace   = "/workspace"
	settings    = workspace + "/.sbx"
	agentSocket = "/var/host-services/ssh-auth.sock"
)

var unsafeMount = errors.New("workspace mount or target does not match the reviewed grants")

func checkShares(allowed, selected []share) error {
	for i, mount := range selected {
		p := mount.Destination
		if path.Clean(p) != p || strings.ContainsRune(p, 0) ||
			!(strings.HasPrefix(p, "/home/sandbox/") || strings.HasPrefix(p, "/mnt/") || p == "/references" || p == "/datasets") ||
			(mount.Kind != "file" && mount.Kind != "directory") || !slices.Contains(allowed, mount) {
			return unsafeMount
		}
		for _, other := range selected[:i] {
			if strings.HasPrefix(p+"/", other.Destination+"/") || strings.HasPrefix(other.Destination+"/", p+"/") {
				return unsafeMount
			}
		}
	}
	return nil
}

func workspaceShares(grants []share) []share {
	return append([]share{{workspace, "directory", true}, {settings, "directory", false}}, grants...)
}

var unescape = strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`)

func anchorSources(table string, grants []share) (map[string]string, error) {
	return mountSources(table, grants, true)
}

func verifyUserMounts(table string, grants []share) error {
	_, err := mountSources(table, grants, false)
	return err
}

func mountSources(table string, grants []share, hasDisk bool) (map[string]string, error) {
	if err := checkShares(grants, grants); err != nil {
		return nil, err
	}
	entries := make(map[string][]string)
	for line := range strings.Lines(table) {
		fields := strings.Fields(line)
		if len(fields) < 10 || fields[len(fields)-4] != "-" {
			return nil, unsafeMount
		}
		target := unescape.Replace(fields[4])
		if _, found := entries[target]; found {
			return nil, unsafeMount
		}
		entries[target] = fields
	}
	sources := map[string]string{}
	disk := entries[dataMount]
	if hasDisk {
		if disk == nil || disk[3] != "/" || disk[len(disk)-3] != "ext4" || !strings.HasPrefix(disk[5], "rw,") && disk[5] != "rw" {
			return nil, unsafeMount
		}
		device := disk[len(disk)-2]
		if ok, _ := path.Match("/dev/vd[c-z]", device); !ok {
			return nil, unsafeMount
		}
		sources[dataMount] = device
	} else if disk != nil {
		return nil, unsafeMount
	}
	for _, grant := range workspaceShares(grants) {
		m := entries[grant.Destination]
		if m == nil || m[len(m)-3] != "virtiofs" {
			return nil, unsafeMount
		}
		var foundMode bool
		for option := range strings.SplitSeq(m[5], ",") {
			if option != "rw" && option != "ro" {
				continue
			}
			if foundMode || (option == "rw") != grant.Writable {
				return nil, unsafeMount
			}
			foundMode = true
		}
		if !foundMode {
			return nil, unsafeMount
		}
		root := unescape.Replace(m[3])
		if !path.IsAbs(root) || root == "/" || path.Clean(root) != root {
			return nil, unsafeMount
		}
		if grant.Destination == settings {
			w := entries[workspace]
			if m[2] != w[2] || m[3] != w[3]+"/.sbx" {
				return nil, unsafeMount
			}
		} else if grant.Kind == "directory" && path.Dir(root) != "/" || strings.Count(root, "/") > 2 {
			return nil, unsafeMount
		}
		sources[grant.Destination] = "/run/virtiofs" + root
	}
	for target, entry := range entries {
		if entry[len(entry)-3] == "virtiofs" && sources[target] == "" {
			return nil, unsafeMount
		}
	}
	return sources, nil
}
