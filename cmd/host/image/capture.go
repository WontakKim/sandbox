package image

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	"golang.org/x/sys/unix"
)

var workspaceRef = regexp.MustCompile(`^workspace/[0-9a-f]{64}$`)

func (d *Definition) Reference() string { return d.ref }

func private(info *unix.Stat_t) bool {
	return info.Uid == uint32(os.Getuid()) && info.Mode&0022 == 0
}

func directory(path string) (*os.File, error) {
	if !filepath.IsAbs(path) || filepath.Clean(path) != path {
		return nil, fmt.Errorf("expected a canonical absolute directory: %q", path)
	}
	fd, err := unix.Open(path, unix.O_DIRECTORY|unix.O_CLOEXEC|unix.O_NOFOLLOW_ANY, 0)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	return os.NewFile(uintptr(fd), path), nil
}

func checkDirectory(dir *os.File) error {
	var info unix.Stat_t
	if err := unix.Fstat(int(dir.Fd()), &info); err != nil {
		return err
	}
	if !private(&info) {
		return fmt.Errorf("%q must be owned by you and not writable by group or others", dir.Name())
	}
	return nil
}

func sameVersion(a, b unix.Stat_t) bool {
	return a.Dev == b.Dev && a.Ino == b.Ino && a.Size == b.Size && a.Ctim == b.Ctim && a.Mtim == b.Mtim
}

// Check spelling as well as identity: the host can be case-insensitive,
// but COPY runs against case-sensitive Linux paths.
func exact(dir *os.File, name string) error {
	if _, err := dir.Seek(0, io.SeekStart); err != nil {
		return err
	}
	names, err := dir.Readdirnames(-1)
	if err != nil {
		return err
	}
	if !slices.Contains(names, name) {
		return fmt.Errorf("missing exact input %q", name)
	}
	return nil
}

func readInput(dir *os.File, path string, remaining int64) ([]byte, error) {
	name, rest, nested := strings.Cut(path, "/")
	fd := int(dir.Fd())
	var before, opened, after unix.Stat_t
	if err := unix.Fstatat(fd, name, &before, unix.AT_SYMLINK_NOFOLLOW); err != nil {
		return nil, err
	}
	if err := exact(dir, name); err != nil {
		return nil, err
	}
	if !private(&before) || (nested && before.Mode&unix.S_IFMT != unix.S_IFDIR) || (!nested && (before.Mode&unix.S_IFMT != unix.S_IFREG || before.Nlink != 1)) {
		return nil, fmt.Errorf("unsafe image input %q: check ownership, permissions and links", name)
	}
	flags := unix.O_NOFOLLOW | unix.O_CLOEXEC | unix.O_NONBLOCK
	if nested {
		flags |= unix.O_DIRECTORY
	}
	child, err := unix.Openat(fd, name, flags, 0)
	if err != nil {
		return nil, err
	}
	file := os.NewFile(uintptr(child), name)
	defer file.Close()
	if err := unix.Fstat(child, &opened); err != nil {
		return nil, err
	}
	if !sameVersion(before, opened) {
		return nil, fmt.Errorf("image input %q changed before capture", name)
	}
	var data []byte
	if nested {
		data, err = readInput(file, rest, remaining)
	} else {
		if before.Size < 0 || before.Size > remaining {
			return nil, errors.New("build input limit exceeded: use at most 1 MiB for the Containerfile and 64 MiB for the entire context")
		}
		data = make([]byte, before.Size)
		_, err = io.ReadFull(file, data)
	}
	if err != nil {
		return nil, err
	}
	if err := unix.Fstatat(fd, name, &after, unix.AT_SYMLINK_NOFOLLOW); err != nil {
		return nil, err
	}
	if !sameVersion(before, after) || (!nested && int64(len(data)) != before.Size) {
		return nil, fmt.Errorf("image input %q changed during capture", name)
	}
	return data, nil
}

func capture(dir *os.File, ref string) (*Definition, error) {
	if err := checkDirectory(dir); err != nil {
		return nil, err
	}
	var before, after unix.Stat_t
	if err := unix.Fstat(int(dir.Fd()), &before); err != nil {
		return nil, err
	}
	recipe, err := readInput(dir, "Containerfile", 1<<20)
	if err != nil {
		return nil, err
	}
	d, err := parseRecipe(ref, recipe)
	if err != nil {
		return nil, err
	}
	d.files = make(map[string][]byte, len(d.sources))
	remaining := int64(64<<20 - len(recipe))
	for _, path := range d.sources {
		data, err := readInput(dir, path, remaining)
		remaining -= int64(len(data))
		if err != nil {
			return nil, fmt.Errorf("COPY %q: %w", path, err)
		}
		d.files[path] = data
	}
	if err := unix.Lstat(dir.Name(), &after); err != nil {
		return nil, err
	}
	if !sameVersion(before, after) {
		return nil, errors.New("definition directory changed during capture")
	}
	return d, nil
}

// CaptureWorkspace requires a trusted project and the identity used for approval.
// A nil definition without error means no Containerfile was present.
func CaptureWorkspace(project string, identity os.FileInfo, workspaceID string) (*Definition, error) {
	ref := "workspace/" + workspaceID
	if !workspaceRef.MatchString(ref) || identity == nil {
		return nil, errors.New("invalid workspace identity")
	}
	root, err := directory(project)
	if err != nil {
		return nil, err
	}
	defer root.Close()
	info, err := root.Stat()
	if err != nil {
		return nil, err
	}
	if !os.SameFile(info, identity) {
		return nil, errors.New("workspace changed before image capture")
	}
	fd, err := unix.Openat(int(root.Fd()), ".sbx", unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if errors.Is(err, unix.ENOENT) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	dir := os.NewFile(uintptr(fd), filepath.Join(project, ".sbx"))
	defer dir.Close()
	var recipe unix.Stat_t
	err = unix.Fstatat(fd, "Containerfile", &recipe, unix.AT_SYMLINK_NOFOLLOW)
	if errors.Is(err, unix.ENOENT) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if err := checkDirectory(root); err != nil {
		return nil, err
	}
	if err := exact(root, ".sbx"); err != nil {
		return nil, err
	}
	d, err := capture(dir, ref)
	if err != nil {
		return nil, fmt.Errorf(".sbx/Containerfile: %w", err)
	}
	return d, nil
}

func checkedDirectory(path string) (*os.File, error) {
	dir, err := directory(path)
	if err != nil {
		return nil, err
	}
	if err := checkDirectory(dir); err != nil {
		dir.Close()
		return nil, err
	}
	return dir, nil
}

func globalDirectory(root string) (*os.File, error) {
	for _, path := range []string{root, filepath.Join(root, "images")} {
		dir, err := checkedDirectory(path)
		if err != nil {
			return nil, err
		}
		dir.Close()
	}
	return checkedDirectory(filepath.Join(root, "images/global"))
}

func CaptureNamed(root, name string) (*Definition, error) {
	ref, err := Reference(name)
	if err != nil {
		return nil, err
	}
	if strings.HasPrefix(ref, "builtin/") {
		return Builtin(name)
	}
	global, err := globalDirectory(root)
	if err != nil {
		return nil, err
	}
	defer global.Close()
	if err := exact(global, name); err != nil {
		return nil, err
	}
	dir, err := directory(filepath.Join(global.Name(), name))
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	return capture(dir, ref)
}

// Catalog returns valid named definitions even when other entries are unreadable.
func Catalog(root string) ([]*Definition, error) {
	var defs []*Definition
	var issues []error
	names := slices.Clone(builtinNames)
	global, err := globalDirectory(root)
	if err == nil {
		defer global.Close()
		entries, err := global.Readdirnames(-1)
		if err != nil {
			issues = append(issues, err)
		}
		slices.Sort(entries)
		for _, name := range entries {
			if slices.Contains(builtinNames, name) {
				issues = append(issues, fmt.Errorf("reserved global name %q", name))
				continue
			}
			names = append(names, name)
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		issues = append(issues, err)
	}
	for _, name := range names {
		d, err := CaptureNamed(root, name)
		if err != nil {
			issues = append(issues, fmt.Errorf("%q: %w", name, err))
			continue
		}
		defs = append(defs, d)
	}
	return defs, errors.Join(issues...)
}
