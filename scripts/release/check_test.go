package main

import (
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func newWorkflow(t *testing.T) *checkout {
	f := newCheckout(t)
	f.env["GITHUB_ACTIONS"] = "true"
	f.env["GITHUB_SERVER_URL"] = "https://github.com"
	f.env["GITHUB_REF"] = "refs/heads/main"
	f.env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
	f.env["GITHUB_OUTPUT"] = filepath.Join(f.dir, "output")
	return f
}

func (f *checkout) noOutput() {
	f.t.Helper()
	if _, err := os.Stat(f.env["GITHUB_OUTPUT"]); !errors.Is(err, os.ErrNotExist) {
		f.t.Fatalf("expected no workflow output, got %v", err)
	}
}

func (f *checkout) selectedRelease() {
	f.t.Helper()
	f.run("check", true)
	fields := strings.Split(strings.TrimSuffix(f.read("output"), "\n"), "\n")
	if !slices.Contains(fields, "tag=v1.2.9") || !slices.Contains(fields, "source_sha256="+f.digest) || !f.downloaded() {
		f.t.Fatalf("invalid release selection: %q", fields)
	}
	if !slices.ContainsFunc(f.calls, func(c call) bool { return c.Tool == "git" && c.Args[0] == "ls-remote" }) {
		f.t.Fatal("did not inspect the remote refs")
	}
}

func pushCheckout(t *testing.T, previous string) *checkout {
	f := newWorkflow(t)
	f.env["GITHUB_EVENT_NAME"] = "push"
	if previous == "absent" {
		if err := os.Remove(filepath.Join(f.dir, "cmd/cli/VERSION")); err != nil {
			t.Fatal(err)
		}
		f.commitSource()
	} else if previous != "1.2.9" {
		f.write("cmd/cli/VERSION", previous+"\n")
		f.commitSource()
	}
	f.env["BEFORE"] = f.commit
	// The immediate parent is not the base of a multi-commit push.
	f.write("cmd/cli/VERSION", "0.1.0\n")
	f.commitSource()
	f.write("cmd/cli/VERSION", "1.2.9\n")
	f.commitSource()
	return f
}

func TestReleasePushComparesTheEntirePush(t *testing.T) {
	for _, previous := range []string{"absent", "1.2.9", "1.2.8"} {
		t.Run(previous, func(t *testing.T) {
			f := pushCheckout(t, previous)
			if previous == "1.2.8" {
				f.selectedRelease()
			} else {
				f.run("check", true)
				if f.read("output") != "tag=\n" || f.downloaded() {
					t.Fatal("a first or unchanged CLI version must skip publication")
				}
			}
			before := f.env["BEFORE"]
			var fetched, compared bool
			for _, c := range f.calls {
				if c.Tool != "git" {
					continue
				}
				switch c.Args[0] {
				case "fetch":
					fetched = slices.Contains(c.Args, "origin") && slices.Contains(c.Args, before) && slices.Contains(c.Args, "--no-tags")
				case "show":
					compared = fetched && slices.Contains(c.Args, before+":cmd/cli/VERSION")
				}
			}
			if !fetched || compared != (previous != "absent") {
				t.Fatalf("did not inspect the pushed base: %+v", f.calls)
			}
		})
	}
}

func TestReleasePushRejectsLinkedBase(t *testing.T) {
	f := newWorkflow(t)
	path := filepath.Join(f.dir, "cmd/cli/VERSION")
	if err := os.Rename(path, path+".saved"); err != nil {
		t.Fatal(err)
	}
	// A Git symlink blob contains its target path, not a version file.
	if err := os.Symlink("1.2.8", path); err != nil {
		t.Fatal(err)
	}
	f.commitSource()
	f.env["GITHUB_EVENT_NAME"], f.env["BEFORE"] = "push", f.commit
	if err := os.Rename(path+".saved", path); err != nil {
		t.Fatal(err)
	}
	f.commitSource()
	f.run("check", false)
	f.noOutput()
}

func TestReleasePushInvalidBaseFailsClosed(t *testing.T) {
	for _, previous := range []string{"1.2.10", "1.2.08", "1.2", "1.2.8-rc1", ""} {
		f := pushCheckout(t, previous)
		f.run("check", false)
		f.noOutput()
		if f.downloaded() {
			t.Errorf("downloaded after invalid previous version %q", previous)
		}
	}
	f := pushCheckout(t, "1.2.8")
	for _, failure := range []string{"fetch", "ls-tree", "show"} {
		f.env["FAIL"] = failure
		if diag := f.run("check", false); !strings.Contains(diag, failure) || f.downloaded() {
			t.Errorf("expected a Git failure for %s, got %q", failure, diag)
		}
		f.noOutput()
	}
	delete(f.env, "FAIL")
	for _, before := range []string{"", "main", strings.Repeat("0", 40)} {
		f.env["BEFORE"] = before
		f.run("check", false)
		f.noOutput()
		if f.downloaded() || slices.ContainsFunc(f.calls, func(c call) bool { return c.Tool == "git" && c.Args[0] == "fetch" }) {
			t.Errorf("contacted remote with invalid base %q", before)
		}
	}
}

func TestReleaseManualCheck(t *testing.T) {
	f := newWorkflow(t)
	f.selectedRelease()
}

func TestReleaseCheckRefusesUnsafeContext(t *testing.T) {
	for key, value := range map[string]string{
		"GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_REF": "refs/heads/dev", "GITHUB_EVENT_NAME": "pull_request",
		"FAIL": "ls-remote",
	} {
		t.Run(key, func(t *testing.T) {
			f := newWorkflow(t)
			f.env[key] = value
			f.run("check", false)
			f.noOutput()
			if f.downloaded() {
				t.Error("downloaded in an invalid context")
			}
		})
	}
	f := newWorkflow(t)
	main := f.read("refs")
	for _, refs := range []string{"", main + main, strings.Repeat("c", 40) + "\trefs/heads/main\n", main + f.commit + "\trefs/tags/v1.2.9\n"} {
		f.write("refs", refs)
		if diag := f.run("check", false); !strings.Contains(diag, "remote") || f.downloaded() {
			t.Fatalf("expected remote rejection before download for %q, got %q", refs, diag)
		}
		f.noOutput()
	}
	f.write("refs", main)
	f.write("archive", "")
	f.run("check", false)
	f.noOutput()
}

func TestReleaseRejectsInvalidInputsBeforeDownload(t *testing.T) {
	f := newWorkflow(t)
	for _, version := range []string{"v1.2.9", "01.2.9", "1.2", "1.2.9-rc1", "1.２.9", "1.2.9/.."} {
		f.write("cmd/cli/VERSION", version+"\n")
		f.commitSource()
		f.run("check", false)
		f.noOutput()
		if f.downloaded() {
			t.Fatalf("downloaded an archive for %q", version)
		}
	}
	f.write("cmd/cli/VERSION", "1.2.9\n")
	empty := f.formula
	previous := f.expectedFormula()
	for _, formula := range []string{"", empty + empty, previous, strings.Replace(previous, "1.2.9", "1.2.10", 1), strings.Replace(empty, endStable, "  invalid\n"+endStable, 1)} {
		f.formula = formula
		f.write("Formula/sbx.rb", formula)
		f.commitSource()
		f.run("check", false)
		f.noOutput()
		if f.downloaded() {
			t.Fatal("downloaded before validating the stable section")
		}
	}
}
