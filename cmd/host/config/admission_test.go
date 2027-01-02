package config

import (
	"os"
	"testing"

	"golang.org/x/sys/unix"
)

func TestProtectedStateAndBypass(t *testing.T) {
	p := fixture(t)
	must(t, os.MkdirAll(p.Home+"/.sbx/state", 0700))
	for _, path := range []string{"/", p.Home, p.Home + "/.sbx", p.Home + "/.sbx/state"} {
		q := p
		q.Path = path
		var st unix.Stat_t
		must(t, unix.Stat(path, &st))
		q.Identity = Identity{st.Dev, st.Ino}
		if q.verify() == nil {
			t.Error("workspace contains or exposes private storage", path)
		}
	}
	must(t, os.Mkdir(p.Path+"/.sbx", 0700))
	o := Options{NoConfig: true}
	if _, err := p.Resolve(o, func(r Review) (Decision, error) {
		if r.Initial {
			must(t, os.Rename(p.Path+"/.sbx", p.Path+"/old"))
			must(t, os.Mkdir(p.Path+"/.sbx", 0700))
		}
		return Approve, nil
	}); err == nil {
		t.Fatal("replaced settings root during initial consent")
	}
}

func TestBypassNoAutomaticGrants(t *testing.T) {
	p := fixture(t)
	calls := 0
	plan, err := p.Resolve(Options{NoConfig: true}, func(r Review) (Decision, error) {
		calls++
		if !r.Initial || len(r.Grants) != 0 {
			return Cancel, nil
		}
		return Approve, nil
	})
	must(t, err)
	if calls != 1 || plan.Restricted || plan.TrustHostCAs || plan.WantsGit(nil) {
		t.Fatal("unexpected automatic access")
	}
	if _, err = p.Resolve(Options{NoConfig: true, Reverse: []int{4242}}, nil); err == nil {
		t.Fatal("bypass approved reverse port")
	}
}

func TestMissingHistoryBindingBlocksRecheck(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/.sbx/config.yaml", "claude: {sessions: true}")
	image := Image{Command: "claude"}
	a, err := resolved(t, p).Authorize(image, "", allow)
	must(t, err)
	entries, err := os.ReadDir(p.Home + "/.sbx/state/trust")
	must(t, err)
	for _, entry := range entries {
		if entry.Name() != p.WorkspaceID+".json" {
			must(t, os.Remove(p.Home+"/.sbx/state/trust/"+entry.Name()))
		}
	}
	if a.Recheck() == nil {
		t.Fatal("history binding missing yet admission still valid")
	}
}

func TestImportedSearchPathsCannotShadowShares(t *testing.T) {
	p := fixture(t)
	put(t, p.Home+"/data/a", "text")
	put(t, p.Path+"/.sbx/config.yaml", "share: [{source: ~/data, target: /datasets}]\nenv: [NODE_PATH]")
	plan := resolved(t, p)
	if _, err := plan.Process(Input{Environment: map[string]string{"NODE_PATH": "/datasets/modules"}}); err == nil {
		t.Fatal("accepted imported runtime path overlapping additional mount")
	}
}
