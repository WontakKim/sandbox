package main

import (
	"slices"
	"strings"
	"testing"
)

func newPublication(t *testing.T) *checkout {
	f := newWorkflow(t)
	f.env["TAG"], f.env["SOURCE_SHA256"] = "v1.2.9", f.digest
	main := f.read("refs")
	tag := f.commit + "\trefs/tags/v1.2.9\n"
	f.write("after-api", tag+main)
	f.write("after-release", main+tag)
	return f
}

func (f *checkout) checkGitHub(c call) {
	f.t.Helper()
	var positional, fields []string
	var method, repo, notes string
	var verifyTag bool
	for i := 1; i < len(c.Args); i++ {
		arg := c.Args[i]
		if arg == "--verify-tag" {
			verifyTag = true
			continue
		}
		if !strings.HasPrefix(arg, "-") {
			positional = append(positional, arg)
			continue
		}
		i++
		if i == len(c.Args) {
			f.t.Fatalf("incomplete gh request: %q", c.Args)
		}
		switch arg {
		case "--method", "-X":
			method = c.Args[i]
		case "--raw-field", "-f":
			fields = append(fields, c.Args[i])
		case "--repo", "-R":
			repo = c.Args[i]
		case "--title", "-t":
		case "--notes", "-n":
			notes = c.Args[i]
		default:
			f.t.Fatalf("unexpected gh option: %q", arg)
		}
	}
	switch c.operation() {
	case "api":
		slices.Sort(fields)
		if method != "POST" || !slices.Equal(positional, []string{"repos/" + repository + "/git/refs"}) || !slices.Equal(fields, []string{"ref=refs/tags/v1.2.9", "sha=" + f.commit}) {
			f.t.Fatalf("unexpected tag request: %q", c.Args)
		}
	case "release":
		if !slices.Equal(positional, []string{"create", "v1.2.9"}) || repo != repository || !verifyTag ||
			!strings.Contains(notes, f.url) || !strings.Contains(notes, f.digest) || !strings.Contains(notes, "Go") || !strings.Contains(notes, "source") {
			f.t.Fatalf("expected source-only release of the verified tag: %q", c.Args)
		}
	default:
		f.t.Fatalf("unexpected gh request: %q", c.Args)
	}
}

func (f *checkout) writes(want ...string) {
	f.t.Helper()
	var got []string
	var checked bool
	for _, c := range f.calls {
		switch op := c.operation(); op {
		case "ls-remote":
			checked = true
		case "commit", "api", "release", "push":
			if op != "api" && !checked {
				f.t.Errorf("did not verify remote refs before %s", op)
			}
			checked = false
			got = append(got, op)
		}
	}
	if !slices.Equal(got, want) {
		f.t.Fatalf("writes %q, want %q", got, want)
	}
}

func (f *checkout) noWrites() {
	f.t.Helper()
	f.writes()
	if f.read("Formula/sbx.rb") != f.formula || f.git("rev-parse", "HEAD") != f.commit+"\n" {
		f.t.Fatal("checkout modified")
	}
}

func TestReleasePublish(t *testing.T) {
	f := newPublication(t)
	f.git("add", "archive")
	f.run("publish", true)
	f.writes("commit", "api", "release", "push")
	if !f.downloaded() || f.git("rev-parse", "HEAD^") != f.commit+"\n" || f.git("diff", "--name-only", f.commit, "HEAD") != "Formula/sbx.rb\n" {
		t.Fatal("expected an independently verified formula-only commit on top of the source")
	}
	if f.read("Formula/sbx.rb") != f.expectedFormula() || f.git("show", "HEAD:Formula/sbx.rb") != f.expectedFormula() {
		t.Fatal("committed formula does not pin the source archive")
	}
}

func TestReleasePublishRefusesWritesOnMismatch(t *testing.T) {
	for key, value := range map[string]string{
		"GITHUB_ACTIONS": "false", "GH_TOKEN": "", "TAG": "v1.2.8", "GITHUB_REF": "refs/tags/v1.2.9", "SOURCE_SHA256": "",
	} {
		t.Run(key, func(t *testing.T) {
			f := newPublication(t)
			f.env[key] = value
			f.run("publish", false)
			f.noWrites()
		})
	}
	f := newPublication(t)
	f.write("archive", "changed")
	if diag := f.run("publish", false); !strings.Contains(diag, "SHA-256") || !f.downloaded() {
		t.Fatalf("did not detect changed archive: %s", diag)
	}
	f.noWrites()
	f.write("archive", archive)
	for _, refs := range []string{strings.Repeat("c", 40) + "\trefs/heads/main\n", f.read("after-api")} {
		f.write("refs", refs)
		if diag := f.run("publish", false); !strings.Contains(diag, "remote") {
			t.Fatalf("expected stale main or existing tag refusal: %s", diag)
		}
		f.noWrites()
	}
}

func TestReleaseStopsAtFailedOrMovedPublication(t *testing.T) {
	for _, stage := range []string{"api", "release"} {
		want := []string{"commit", "api"}
		if stage == "release" {
			want = append(want, "release")
		}
		t.Run(stage+" failure", func(t *testing.T) {
			f := newPublication(t)
			f.env["FAIL"] = stage
			f.run("publish", false)
			f.writes(want...)
		})
		for _, ref := range []string{"refs/tags/v1.2.9", "refs/heads/main"} {
			t.Run("moved "+ref+" after "+stage, func(t *testing.T) {
				f := newPublication(t)
				path := "after-" + stage
				f.write(path, strings.Replace(f.read(path), f.commit+"\t"+ref, strings.Repeat("c", 40)+"\t"+ref, 1))
				if diag := f.run("publish", false); !strings.Contains(diag, "remote") {
					t.Fatalf("expected moved ref refusal: %s", diag)
				}
				f.writes(want...)
			})
		}
	}
}
