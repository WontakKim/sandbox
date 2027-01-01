package container

import (
	"errors"
	"io/fs"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strings"

	"sbx/cmd/guest/bootstrap"
	"sbx/proto/guest"
)

var unsafeMount = errors.New("workspace mounts do not match the approved sources and targets")

func inside(child, parent string) bool { return strings.HasPrefix(child+"/", parent+"/") }

// Bindings inspects a fresh overlay before any workload can change it.
func Bindings(root string, mounts []*guest.Mount) ([]*guest.Mount, error) {
	var project *guest.Mount
	var extra []*guest.Mount
	for _, m := range mounts {
		if m.GetKind() == guest.Mount_FILE {
			if !bootstrap.ValidID(m.FileId) || m.Tag != "" || m.RelativePath != "" {
				return nil, unsafeMount
			}
		} else if !bootstrap.ValidID(m.GetTag()) || m.FileId != "" {
			return nil, unsafeMount
		}
		if strings.ContainsRune(m.RelativePath+m.Target, 0) ||
			m.RelativePath != "" && (!fs.ValidPath(m.RelativePath) || path.IsAbs(m.RelativePath)) ||
			path.Clean(m.Target) != m.Target {
			return nil, unsafeMount
		}
		switch m.Kind {
		case guest.Mount_PROJECT:
			if project != nil || m.Target != Project || !m.Writable {
				return nil, unsafeMount
			}
			project = m
		case guest.Mount_FILE, guest.Mount_DIRECTORY:
			p := m.Target
			if !(strings.HasPrefix(p, "/home/sandbox/") || strings.HasPrefix(p, "/mnt/") || p == "/references" || p == "/datasets") {
				return nil, unsafeMount
			}
			for _, other := range extra {
				if inside(p, other.Target) || inside(other.Target, p) {
					return nil, unsafeMount
				}
			}
			if err := checkTarget(root, p, true); err != nil {
				return nil, err
			}
			extra = append(extra, m)
		default:
			return nil, unsafeMount
		}
	}
	if project == nil {
		return nil, unsafeMount
	}
	for _, p := range []string{Init, GitDir, Project, "/dev", "/sys", "/proc", "/etc/hosts", "/etc/resolv.conf", Agent} {
		if err := checkTarget(root, p, false); err != nil {
			return nil, err
		}
	}
	if len(extra) > 0 {
		if err := rejectAliases(root, extra); err != nil {
			return nil, err
		}
	}
	settings := &guest.Mount{Tag: project.Tag, RelativePath: path.Join(project.RelativePath, ".sbx"), Kind: guest.Mount_DIRECTORY, Target: Settings}
	protected := path.Join("/", settings.RelativePath)
	for _, m := range extra {
		source := path.Join("/", m.RelativePath)
		if m.Writable && m.Tag == project.Tag && (source == "/" || inside(source, protected) || inside(protected, source)) {
			return nil, unsafeMount
		}
	}
	return append([]*guest.Mount{project, settings}, extra...), nil
}

func checkTarget(root, p string, extra bool) error {
	current := root
	for part := range strings.SplitSeq(p[1:], "/") {
		current += "/" + part
		info, err := os.Lstat(current)
		if errors.Is(err, os.ErrNotExist) {
			return nil
		}
		if err != nil || info.Mode()&os.ModeSymlink != 0 {
			return unsafeMount
		}
		if current == root+p {
			if extra {
				return unsafeMount
			}
			break
		}
		if !info.IsDir() || extra && info.Mode().Perm()&0022 != 0 {
			return unsafeMount
		}
	}
	return nil
}

// Resolve even dangling links: a missing path can become an alias once runc
// creates its mountpoint. Resolve links before each parent-directory component.
func rejectAliases(root string, mounts []*guest.Mount) error {
	links := map[string]string{}
	err := filepath.WalkDir(root, func(name string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.Type()&os.ModeSymlink != 0 {
			link, err := os.Readlink(name)
			if err != nil {
				return err
			}
			links[strings.TrimPrefix(name, root)] = link
		}
		return nil
	})
	if err != nil {
		return err
	}
	for name, target := range links {
		dir := path.Dir(name)
		if path.IsAbs(target) {
			dir = "/"
		}
		parts := strings.Split(target, "/")
		for hops := 0; len(parts) > 0 && hops < 40; {
			dir = path.Join(dir, parts[0])
			parts = parts[1:]
			for _, m := range mounts {
				if dir == m.Target || len(parts) == 0 && inside(m.Target, dir) {
					return unsafeMount
				}
			}
			if next, ok := links[dir]; ok {
				hops++
				dir = path.Dir(dir)
				if path.IsAbs(next) {
					dir = "/"
				}
				parts = append(strings.Split(next, "/"), parts...)
			}
		}
	}
	return nil
}

var unescape = strings.NewReplacer(`\040`, " ", `\011`, "\t", `\012`, "\n", `\134`, `\`)

func VerifyMounts(table string, bindings []*guest.Mount) error {
	expected := map[string]*guest.Mount{}
	for _, m := range bindings {
		expected[m.Target] = m
	}
	var project, settings string
	for line := range strings.Lines(table) {
		f := strings.Fields(line)
		n := len(f)
		if n < 10 || f[n-4] != "-" {
			return unsafeMount
		}
		if f[n-3] != "virtiofs" && !strings.HasPrefix(f[n-3], "fuse") {
			continue
		}
		target := unescape.Replace(f[4])
		m := expected[target]
		if m == nil {
			return unsafeMount
		}
		typeName, source, root := "virtiofs", m.Tag, path.Join("/", m.RelativePath)
		if m.Kind == guest.Mount_FILE {
			typeName, source, root = "fuse.sbx-files", "sbx-files", "/"+m.FileId
		}
		if f[n-3] != typeName || f[n-2] != source || unescape.Replace(f[3]) != root {
			return unsafeMount
		}
		opts := strings.Split(f[5], ",")
		if !slices.Contains(opts, "nodev") || !slices.Contains(opts, "nosuid") || slices.Contains(opts, "ro") == m.Writable ||
			slices.Contains(opts, "rw") != m.Writable {
			return unsafeMount
		}
		switch target {
		case Project:
			project = f[2]
		case Settings:
			settings = f[2]
		}
		delete(expected, target)
	}
	if len(expected) != 0 || project == "" || project != settings {
		return unsafeMount
	}
	return nil
}
