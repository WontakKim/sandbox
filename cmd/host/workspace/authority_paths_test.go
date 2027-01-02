package workspace

import (
	"crypto/rand"
	"fmt"
	"net"
	"os"
	"testing"

	"sbx/cmd/host/config"
	"sbx/cmd/host/state"
	"sbx/cmd/host/storage"
	"sbx/proto/host"
)

func installedFixture(t *testing.T, h *requestHost) string {
	t.Helper()
	dir := h.home + "/tools/bin"
	checkRequest(t, os.MkdirAll(dir+"/system", 0700))
	for _, file := range []string{"sbx", "sbx-host", "system/kernel", "system/runtime.ext4", "system/builder.ext4"} {
		putRequestFile(t, dir+"/"+file, "fixture")
	}
	return dir
}

func approvedShare(t *testing.T, h *requestHost, source string, writable bool) *requestResult {
	t.Helper()
	settings := fmt.Sprintf("trust_host_cas: false\nshare: [{source: %q, target: /datasets, writable: %t}]", source, writable)
	putRequestFile(t, h.home+"/.sbx/config.yaml", settings)
	h.selected.Env = append(h.selected.Env, "GIT_CONFIG_SYSTEM=/image/git")
	s := h.execute(t, h.launch())
	approveSettings(t, s)
	launchDecision(t, s, nextReview(t, s, host.Prompt_HOST_ACCESS, source), host.Decision_APPROVE)
	_, err := s.Recv()
	return h.resolved(t, err)
}

func TestAuthorityAdmission(t *testing.T) {
	h := processFixture(t)
	dir := installedFixture(t, h)
	install, err := inspectInstallation(dir)
	checkRequest(t, err)
	grant := h.home + "/data"
	checkRequest(t, os.Mkdir(grant, 0700))
	r := approvedShare(t, h, grant, true)
	a, err := r.captureAuthority(h.home)
	checkRequest(t, err)
	checkRequest(t, a.checkAccess(t.Context(), install, r.access))
	requireRejected(t, a.checkAccess(t.Context(), install, nil))
	// The approved directory is unchanged, but a new link makes a writable share unsafe.
	checkRequest(t, os.Symlink(h.home, grant+"/link"))
	checkRequest(t, install.preflight(h.owner, r.access.Mounts))
	requireRejected(t, a.checkAccess(t.Context(), install, r.access))
	checkRequest(t, os.Remove(grant+"/link"))
	checkRequest(t, a.checkAccess(t.Context(), install, r.access))
	checkRequest(t, os.Rename(grant, grant+"-old"))
	checkRequest(t, os.Mkdir(grant, 0700))
	requireRejected(t, a.checkAccess(t.Context(), install, r.access))
}

func TestAuthorityInstalledGrant(t *testing.T) {
	for _, tc := range []struct {
		path     string
		writable bool
	}{
		{"/sbx", true}, {"/sbx-host", true}, {"/system", true}, {"/sbx", false},
	} {
		h := processFixture(t)
		dir := installedFixture(t, h)
		install, err := inspectInstallation(dir)
		checkRequest(t, err)
		r := approvedShare(t, h, dir+tc.path, tc.writable)
		a, err := r.captureAuthority(h.home)
		checkRequest(t, err)
		if err := install.preflight(r.workspace, r.access.Mounts); (err != nil) != tc.writable {
			t.Errorf("preflight %s writable=%t: %v", tc.path, tc.writable, err)
		}
		err = a.checkAccess(t.Context(), install, r.access)
		if (err != nil) != tc.writable {
			t.Errorf("grant %s writable=%t: %v", tc.path, tc.writable, err)
		}
	}
}

func TestAuthorityControlPaths(t *testing.T) {
	h := processFixture(t)
	install, err := inspectInstallation(installedFixture(t, h))
	checkRequest(t, err)
	// A private test HOME under /private/tmp would make state.Resolve reject these first.
	for _, path := range []string{"/private", "/private/tmp", "/tmp"} {
		info, err := os.Stat(path)
		checkRequest(t, err)
		id := storage.Identity(info)
		if install.preflight(state.Workspace{Path: path, Directory: id}, nil) == nil {
			t.Errorf("allowed control socket ancestor %s", path)
		}
		grant := config.Grant{Source: config.Source{Path: path, Directory: true, Identity: config.Identity(id)}}
		if install.preflight(h.owner, []config.Grant{grant}) == nil {
			t.Errorf("allowed read-only exposure of control socket ancestor %s", path)
		}
	}
	management, err := os.MkdirTemp("/private/tmp", "sbx-management-")
	checkRequest(t, err)
	t.Cleanup(func() { checkRequest(t, os.Remove(management)) })
	var run [16]byte
	_, err = rand.Read(run[:])
	checkRequest(t, err)
	fallback := fmt.Sprintf("/private/tmp/sbx-%x", run)
	checkRequest(t, os.Mkdir(fallback, 0700))
	t.Cleanup(func() { checkRequest(t, os.Remove(fallback)) })
	for _, path := range []string{management, fallback} {
		w, err := h.store.Resolve(path)
		checkRequest(t, err)
		if install.preflight(w, nil) == nil {
			t.Errorf("allowed private endpoint directory %s as project", path)
		}
	}
	r := approvedShare(t, h, management, false)
	if install.preflight(r.workspace, r.access.Mounts) == nil {
		t.Fatal("allowed a read-only grant of a management endpoint directory")
	}
	socket := management + "/host.sock"
	listener, err := net.Listen("unix", socket)
	checkRequest(t, err)
	defer listener.Close()
	info, err := os.Stat(socket)
	checkRequest(t, err)
	grant := config.Grant{Source: config.Source{Path: socket, Identity: config.Identity(storage.Identity(info))}}
	if install.preflight(h.owner, []config.Grant{grant}) == nil {
		t.Fatal("allowed direct exposure of a management socket")
	}
	ordinary, err := os.MkdirTemp("/private/tmp", "sbx-management-tools-")
	checkRequest(t, err)
	t.Cleanup(func() { checkRequest(t, os.Remove(ordinary)) })
	w, err := h.store.Resolve(ordinary)
	checkRequest(t, err)
	checkRequest(t, install.preflight(w, nil))
}

func TestAuthorityMovedPaths(t *testing.T) {
	h := requestFixture(t)
	dir := installedFixture(t, h)
	install, err := inspectInstallation(dir)
	checkRequest(t, err)
	checkRequest(t, os.Rename(h.owner.Path, h.owner.Path+"-original"))
	checkRequest(t, os.Symlink(dir, h.owner.Path))
	if install.preflight(h.owner, nil) == nil {
		t.Error("project redirected to the installation")
	}
	checkRequest(t, os.Remove(h.owner.Path))
	checkRequest(t, os.Rename(h.owner.Path+"-original", h.owner.Path))
	checkRequest(t, os.Rename(h.home+"/tools", h.owner.Path+"/tools"))
	checkRequest(t, os.Symlink(h.owner.Path+"/tools", h.home+"/tools"))
	if install.preflight(h.owner, nil) == nil {
		t.Error("installation moved into project via redirected parent")
	}
}

func TestAuthorityInstallation(t *testing.T) {
	h := requestFixture(t)
	dir := installedFixture(t, h)
	install, err := inspectInstallation(dir)
	checkRequest(t, err)
	checkRequest(t, install.preflight(h.owner, nil))
	checkRequest(t, os.Symlink(dir+"/system", h.home+"/link"))
	for _, path := range []string{h.home + "/tools", dir, dir + "/system", h.home + "/link"} {
		w, err := h.store.Resolve(path)
		checkRequest(t, err)
		if install.preflight(w, nil) == nil {
			t.Errorf("allowed writable project %q overlapping the installation", path)
		}
	}
	for _, name := range []string{"sbx", "sbx-host", "system/kernel", "system/runtime.ext4", "system/builder.ext4"} {
		alias := h.owner.Path + "/file"
		checkRequest(t, os.Link(dir+"/"+name, alias))
		if install.preflight(h.owner, nil) == nil {
			t.Errorf("exposed a hard link to %s in the project", name)
		}
		checkRequest(t, os.Remove(alias))
	}
	checkRequest(t, install.preflight(h.owner, nil))
	checkRequest(t, os.Rename(dir, h.owner.Path+"/old"))
	installedFixture(t, h)
	if install.preflight(h.owner, nil) == nil {
		t.Fatal("accepted a replacement installation after relocation into the project")
	}
}
