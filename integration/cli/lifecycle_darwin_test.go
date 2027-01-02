//go:build vm_live

package cli_test

import (
	"crypto/sha256"
	"encoding/json"
	"io"
	"io/fs"
	"maps"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"sbx/proto/host"
)

const defaults = `trust_host_cas: false
network: {default: deny}
env: [MODE=global, KEEP=host]
git: {user: {name: Fixture, email: fixture@example.invalid}}
`

func TestSandbox(t *testing.T) {
	self, err := os.Executable()
	check(t, err)
	bin, err := filepath.EvalSymlinks(filepath.Dir(self))
	check(t, err)
	root, err := os.MkdirTemp("", "cli-")
	check(t, err)
	root, err = filepath.EvalSymlinks(root)
	check(t, err)
	s := sandbox{t, bin, root + "/home", root + "/project"}
	t.Logf("disposable CLI fixture: %s", root)
	check(t, os.MkdirAll(s.home+"/.sbx", 0700))
	check(t, os.MkdirAll(s.project+"/.sbx", 0700))
	write(t, s.home+"/.sbx/config.yaml", defaults)
	write(t, s.project+"/.sbx/Containerfile", `FROM sbx/ubuntu:latest
RUN true && \
    test -d /tmp
COPY label /opt/image-label
`)
	write(t, s.project+"/.sbx/label", "workspace")
	probe, err := os.ReadFile(bin + "/probe")
	check(t, err)
	check(t, os.WriteFile(s.project+"/probe", probe, 0700))
	s.build()
	for _, tc := range []struct {
		name string
		run  func(sandbox)
	}{
		{"commands", sandbox.commands},
		{"projects", sandbox.projects},
		{"loss", sandbox.loss},
		{"stop", sandbox.stop},
		{"recovery", sandbox.recovery},
		{"network", sandbox.network},
		{"grants", sandbox.grants},
		{"agent", sandbox.agent},
		{"trust", sandbox.trust},
	} {
		if !t.Run(tc.name, func(t *testing.T) {
			fixture := s
			fixture.t = t
			write(t, s.project+"/.sbx/config.yaml", "env: [MODE=first]\n")
			tc.run(fixture)
			fixture.stopped()
		}) {
			return
		}
	}
	s.stopped()
	check(t, os.RemoveAll(root))
}

func (s sandbox) build() {
	t := s.t
	s.reject("approval requires", "exec", "--", "touch", "unapproved")
	deny := s.start("exec", "--", "touch", "unapproved")
	deny.expect("(default):", s.project, "[R]estricted")
	deny.send("c")
	deny.finish(1)
	s.stopped()
	absent(t, s.project+"/unapproved", s.home+"/.sbx/images/store/index.json")
	start := time.Now()
	build := s.start("build", "--no-config")
	build.expect("(default):", s.project, "Containerfile", "future changes")
	build.send("t")
	build.finish(0)
	t.Logf("explicit build including public Ubuntu: %v", time.Since(start))
	var rows []*host.Image
	check(t, json.Unmarshal([]byte(s.run("images", "--format", "json")), &rows))
	for _, row := range rows {
		if row.Source == "workspace" && row.GetPackedBytes() > 0 && row.UnpackedBytes == nil {
			s.cached(false)
			return
		}
	}
	t.Fatalf("expected packed, unprepared project image: %v", rows)
}

func (s sandbox) cached(want bool) {
	s.t.Helper()
	if rows := s.run("cache", "ls"); strings.Contains(rows, "workspace") != want {
		s.t.Fatalf("workspace cache presence, want %v: %s", want, rows)
	}
}

func hashes(t *testing.T, dir string) map[string][sha256.Size]byte {
	sums := make(map[string][sha256.Size]byte)
	check(t, filepath.WalkDir(dir, func(path string, entry fs.DirEntry, err error) error {
		if err != nil || entry.IsDir() {
			return err
		}
		if !entry.Type().IsRegular() {
			t.Fatalf("unexpected image entry: %s", path)
		}
		file, err := os.Open(path)
		if err != nil {
			return err
		}
		defer file.Close()
		h := sha256.New()
		if _, err = io.Copy(h, file); err != nil {
			return err
		}
		sums[path] = [sha256.Size]byte(h.Sum(nil))
		return nil
	}))
	if len(sums) == 0 {
		t.Fatalf("nothing to compare in %s", dir)
	}
	return sums
}

const protected = `
test "$(id -u)" -gt 0
test "$PWD" = /workspace
test -d .sbx
test -f source
./probe readonly .sbx/config.yaml .sbx/new
if rm .sbx/config.yaml; then exit 11; fi
./probe protect
mkdir -p nested/.sbx
printf nested > nested/.sbx/source
`

func (s sandbox) commands() {
	t := s.t
	store := s.home + "/.sbx/images/store"
	packed := hashes(t, store)
	git := func(args ...string) {
		cmd := exec.CommandContext(t.Context(), "/usr/bin/git", args...)
		cmd.Dir = s.project
		cmd.Env = []string{"HOME=" + s.home, "PATH=/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM=1"}
		check(t, cmd.Run())
	}
	git("init", "-q", "--template=")
	git("add", "--", ".sbx/config.yaml")
	start := time.Now()
	first := s.start("run", "-w", s.project, "--", "-ec", `
[[ -t 0 && -t 1 && $(stty size) == '40 160' && $1 == PRIVATE && $(cat /opt/image-label) == workspace ]]
[[ $MODE == first && $KEEP == host && $(git config user.name) == Fixture && -z $SSH_AUTH_SOCK ]]
printf 'prepared\n'
read -r value
[[ $value == proceed ]]
printf persisted > source
`+protected+`
cp /proc/sys/kernel/random/boot_id boot
printf PRIVATE > ~/saved
cp ~/saved /tmp/saved
ln -s /mnt/note ~/alias
printf 'peer ready\n'
read -r value
[[ $value == finish && $MODE == first && $(git config user.name) == Fixture && $(cat ~/saved) == PRIVATE ]]
printf 'drained output\n'
exit 37`, "probe", "PRIVATE")
	first.expect("prepared")
	t.Logf("time to first command after build: %v", time.Since(start))
	s.cached(true)
	prepared := s.home + "/.sbx/cache/prepared/workspace"
	before := hashes(t, prepared)
	first.send("proceed")
	first.expect("peer ready")
	expectFile(t, s.project+"/.sbx/config.yaml", "env: [MODE=first]\n")
	expectFile(t, s.project+"/source", "persisted")
	expectFile(t, s.project+"/nested/.sbx/source", "nested")
	absent(t, s.project+"/.sbx/new", s.project+"/moved")
	s.run("exec", "--", "bash", "-ec", `
./probe security
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
grep -Eq '^Seccomp:[[:space:]]+2$' /proc/self/status
blocks=$(find /dev -type b)
[[ -z $blocks && ! -e /opt/buildkitd && ! -e /run/buildkit/buildkitd.sock && ! -e $1 ]]
[[ ! -e ~/.sbx && ! -e /dev/vsock && ! -e /var/host-services/ssh-auth.sock ]]
git -c safe.directory=/workspace diff --exit-code -- .sbx/config.yaml`, "probe", s.home+"/.sbx")
	write(t, s.project+"/.sbx/config.yaml", "env: [MODE=second]\ngit: {user: {name: Project, email: project@example.invalid}}\n")
	git("add", "--", ".sbx/config.yaml")
	start = time.Now()
	join := s.start("shell", "--", "-ec", `
[[ -t 0 && -t 1 && $MODE == second && $KEEP == host && $(git config user.email) == project@example.invalid ]]
tracked=$(git -c safe.directory=/workspace rev-parse :.sbx/config.yaml)
[[ -n $tracked && $(git hash-object .sbx/config.yaml) == "$tracked" ]]
[[ $(cat ~/saved) == PRIVATE && $(cat /tmp/saved) == PRIVATE ]]
printf '<%s>' "$#" "$@"
read -r answer
[[ $answer == second && ! -e ~/isolated && $(cat source) == updated ]]
exit 23`, "probe", "--help", "two words", "", "--", "$HOME; $(false)", "café")
	join.expect("<6><--help><two words><><--><$HOME; $(false)><café>")
	t.Logf("time to active join: %v", time.Since(start))
	start = time.Now()
	isolated := s.start("exec", "-i", "--", "bash", "-ec", `
cmp boot /proc/sys/kernel/random/boot_id
[[ ! -e ~/saved && ! -e /tmp/saved && $(cat source) == persisted ]]
touch ~/isolated
printf updated > source
echo separate
read -r answer
[[ $answer == isolated ]]`)
	isolated.expect("separate")
	t.Logf("time to isolated command: %v", time.Since(start))
	w := s.workspace(3)
	ps := s.processes(w.Id)
	n := 0
	for _, p := range ps {
		if p.Isolated {
			n++
		}
	}
	if len(ps) != 3 || n != 1 {
		t.Fatalf("expected two shared and one isolated: %v", ps)
	}
	out, stderr := s.pipe("pipe input\n", 29, "exec", "--", "bash", "-ec", `[[ ! -t 0 && ! -t 1 && ! -e ~/isolated ]]; cat; printf diagnostic >&2; exit 29`)
	if out != "pipe input\n" || stderr != "diagnostic" {
		t.Fatalf("mixed streams: %q, %q", out, stderr)
	}
	isolated.send("isolated")
	isolated.finish(0)
	join.send("second")
	join.finish(23)
	s.workspace(1)
	s.reject("image", "exec", "--image", "does-not-exist", "--", "echo", "PRIVATE")
	if !maps.Equal(before, hashes(t, prepared)) {
		t.Fatal("runtime writes changed the prepared image")
	}
	decline := s.start("cache", "prune", "--all")
	decline.expect("[y/N]", "workspace/")
	decline.send("n")
	decline.finish(1)
	s.cached(true)
	remove := s.start("cache", "remove", ".")
	remove.approve("workspace/")
	remove.finish(0)
	s.cached(false)
	for i := 0; i < 2; i++ {
		if s.run("exec", "--", "cat", "/tmp/saved") != "PRIVATE" {
			t.Fatal("lost active writable state")
		}
		s.cached(false)
		if i == 0 {
			s.run("exec", "--image", "ubuntu", "--", "bash", "-ec", `cmp boot /proc/sys/kernel/random/boot_id; [[ ! -e /opt/image-label && ! -e /tmp/saved ]]`)
		}
	}
	first.send("finish")
	first.expect("drained output")
	first.finish(37)
	s.stopped()
	if !maps.Equal(packed, hashes(t, store)) {
		t.Fatal("runtime changed the packed image store")
	}
	if s.run("ls", "--quiet") != "" || s.run("ps", "--quiet") != "" {
		t.Fatal("stale inventory after last exit")
	}
	start = time.Now()
	s.run("exec", "--", "bash", "-ec", `[[ ! -e ~/saved && ! -L ~/alias && ! -e /tmp/saved && $(cat source) == updated && $(cat boot) != $(cat /proc/sys/kernel/random/boot_id) ]]`)
	t.Logf("relaunch after cache removal: %v", time.Since(start))
	s.stopped()
	before = hashes(t, prepared)
	s.run("exec", "--", "bash", "-ec", `
cd ~
mkdir -p package/DEBIAN package/usr/bin installed/var/lib/dpkg
printf '%s\n' 'Package: probe' 'Version: 1' 'Architecture: all' 'Maintainer: Fixture <fixture@example.invalid>' 'Description: Local fixture' > package/DEBIAN/control
printf local > package/usr/bin/probe
dpkg-deb --build package probe.deb
dpkg --force-not-root --root="$HOME/installed" -i probe.deb
test "$(cat installed/usr/bin/probe)" = local`)
	s.stopped()
	if !maps.Equal(before, hashes(t, prepared)) || !maps.Equal(packed, hashes(t, store)) {
		t.Fatal("workload changed a published image during shutdown")
	}
	start = time.Now()
	s.run("exec", "--", "bash", "-ec", `[[ ! -e ~/installed && ! -e ~/probe.deb ]]`)
	t.Logf("repeated launch from prepared cache: %v", time.Since(start))
}

func (s sandbox) projects() {
	t := s.t
	other := s.project + "-other"
	check(t, os.Mkdir(other, 0700))
	write(t, s.project+"/project-name", "first")
	write(t, other+"/project-name", "second")
	const hold = `
[[ $(cat project-name) == "$1" ]]
cat /proc/sys/kernel/random/boot_id > project-boot
echo "ready: $1"
read -r
cmp project-boot /proc/sys/kernel/random/boot_id
[[ $(cat project-name) == "$1" ]]`
	first := s.start("run", "--image", "ubuntu", "--", "-ec", hold, "probe", "first")
	first.expect("ready: first")
	id := s.workspace(1).Id
	second := s.start("run", "-w", other, "--image", "ubuntu", "--", "-ec", hold, "probe", "second")
	second.expect("(default):", other)
	second.send("t")
	second.expect("ready: second")

	var rows []*host.Workspace
	check(t, json.Unmarshal([]byte(s.run("ls", "--format", "json")), &rows))
	ids := make(map[string]string)
	for _, row := range rows {
		if row.Status != "running" || row.ProcessCount != 1 {
			t.Fatalf("expected one active command per project: %v", rows)
		}
		ids[row.Path] = row.Id
	}
	if len(rows) != 2 || ids[s.project] != id || ids[other] == "" || ids[other] == id {
		t.Fatalf("expected distinct workspaces for %s and %s: %v", s.project, other, rows)
	}
	boot := func(project string) string {
		data, err := os.ReadFile(project + "/project-boot")
		check(t, err)
		return strings.TrimSpace(string(data))
	}
	firstBoot, secondBoot := boot(s.project), boot(other)
	if firstBoot == "" || secondBoot == "" || firstBoot == secondBoot {
		t.Fatalf("expected distinct guest boots, got %q and %q", firstBoot, secondBoot)
	}
	second.send("done")
	second.finish(0)
	first.send("done")
	first.finish(0)
}
