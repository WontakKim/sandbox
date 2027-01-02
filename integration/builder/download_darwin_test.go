//go:build vm_live

package builder_test

import (
	"archive/tar"
	"context"
	_ "embed"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/containerd/containerd/v2/pkg/archive/compression"

	"sbx/cmd/host/builder"
	"sbx/cmd/host/config"
	"sbx/cmd/host/image"
	"sbx/cmd/host/state"
	"sbx/images/container/builtin"
)

//go:embed testdata/download.sh
var downloadFixture string

func TestAgentDownloads(t *testing.T) {
	// Release expectations are independent of the packaged recipes.
	releases := []struct{ name, url, pin string }{
		{"claude", "https://downloads.claude.ai/claude-code-releases/2.1.352/linux-arm64/claude", "c8cb45c2b0d99c8ff8c8d5c82bee3164a367da500de74635afb656278edf8588"},
		{"codex", "https://releases.openai.com/codex/releases/0.179.0/codex-package-aarch64-unknown-linux-musl.tar.gz", "2e03124a73bd05e332fca1d82beccdcdc05890ec3629fba919aa4044bec7d179"},
		{"pi", "https://github.com/earendil-works/pi/releases/download/v1.12.0/pi-linux-arm64.tar.gz", "5c3c02ebf6df79153b7dba9642b57f42868e00bc6439f43c258b80bb6ac270b7"},
	}
	const installed = "downloaded verified install success executable"
	cases := []struct{ bundle, issuer, scenario, want string }{
		{"public", "public", "valid", installed},
		{"custom", "custom", "valid", installed},
		{"custom", "public", "valid", installed},
		{"public", "custom", "valid", "untrusted failure"},
		{"public", "public", "http-error", "http-error failure"},
		{"public", "public", "corrupt", "downloaded mismatch failure"},
		{"custom", "custom", "corrupt", "downloaded mismatch failure"},
	}
	var driver strings.Builder
	driver.WriteString(downloadFixture)
	type observation struct{ name, trace string }
	var expected []observation
	for _, release := range releases {
		run := downloadRun(t, release.name, release.pin)
		fmt.Fprintf(&driver, "\ncat > release <<'RUN'\n%s\nRUN\nprepare %s %s\n", run, release.name, release.pin)
		for _, c := range cases {
			fmt.Fprintf(&driver, "observe %s %s %s\n", c.bundle, c.issuer, c.scenario)
			name := strings.Join([]string{release.name, c.bundle, c.issuer, c.scenario}, "/")
			want := fmt.Sprintf("%s curl %s =https --fail --location %s public %s", name, release.url, c.bundle, c.want)
			if release.name == "pi" && c.want == installed {
				want += " package.json"
			}
			expected = append(expected, observation{name, want})
		}
	}
	traces := buildDownloadFixture(t, driver.String())
	if len(traces) != len(expected) {
		t.Fatalf("expected %d download results, got %d: %q", len(expected), len(traces), traces)
	}
	for i, want := range expected {
		t.Run(want.name, func(t *testing.T) {
			if traces[i] != want.trace {
				t.Errorf("got  %q\nwant %q", traces[i], want.trace)
			}
		})
	}
}

func downloadRun(t *testing.T, name, pin string) string {
	t.Helper()
	recipe, err := builtin.Read(name)
	check(t, err)
	text := strings.ReplaceAll(string(recipe), "\r\n", "\n")
	var runs []string
	for line := range strings.SplitSeq(strings.ReplaceAll(text, "\\\n", ""), "\n") {
		if run, ok := strings.CutPrefix(strings.TrimSpace(line), "RUN --mount=type=secret,id=sbx-download-ca "); ok {
			runs = append(runs, run)
		}
	}
	if len(runs) != 1 || !strings.Contains(runs[0], pin) {
		t.Fatalf("expected one download RUN with the approved %s release pin", name)
	}
	return runs[0]
}

func buildDownloadFixture(t *testing.T, driver string) []string {
	t.Helper()
	home, err := filepath.EvalSymlinks(t.TempDir())
	check(t, err)
	b := builder.Builder{Home: home, SystemDir: os.Getenv("SBX_TEST_SYSTEM")}
	if b.SystemDir == "" {
		t.Fatal("set SBX_TEST_SYSTEM to the freshly assembled VM directory")
	}
	journal, err := state.Open(home)
	check(t, err)
	w, err := journal.Resolve(t.TempDir())
	check(t, err)
	info, err := os.Stat(w.Path)
	check(t, err)
	dir := w.Path + "/.sbx"
	check(t, os.Mkdir(dir, 0700))
	const recipe = `FROM sbx/ubuntu:latest
USER root
COPY download.sh /download.sh
RUN /bin/sh /download.sh
USER sandbox
`
	check(t, os.WriteFile(dir+"/Containerfile", []byte(recipe), 0600))
	check(t, os.WriteFile(dir+"/download.sh", []byte(driver), 0600))
	project := config.Project{Home: home, Path: w.Path, WorkspaceID: w.ID, Identity: config.Identity(w.Directory)}
	plan, err := project.Resolve(config.Options{Build: true, NoConfig: true}, func(review config.Review) (config.Decision, error) {
		if review.Initial && review.Path == w.Path && len(review.Grants) == 0 {
			return config.Approve, nil
		}
		return config.Cancel, nil
	})
	check(t, err)
	definition, err := image.CaptureWorkspace(w.Path, info, w.ID)
	check(t, err)
	recheck := func(context.Context) error {
		if err := plan.Recheck(); err != nil {
			return err
		}
		current, err := image.CaptureWorkspace(w.Path, info, w.ID)
		if err != nil {
			return err
		}
		if current == nil || current.InputDigest("") != definition.InputDigest("") {
			return errors.New("download fixture changed after approval")
		}
		return nil
	}
	pin, err := b.Resolve(t.Context(), builder.Request{
		Definition: definition, Explicit: true, Recheck: recheck,
		// This test exclusively owns the temporary project's approval.
		Fence: func(context.Context) (func(), error) { return func() {}, nil },
	})
	check(t, err)
	defer pin.Close()
	return downloadTraces(t, pin)
}

// Builder redacts RUN output. Read only the fixture's trace from its final layer.
func downloadTraces(t *testing.T, pin *image.Pin) []string {
	t.Helper()
	path, err := pin.LayerPath(len(pin.Layers) - 1)
	check(t, err)
	file, err := os.Open(path)
	check(t, err)
	defer file.Close()
	stream, err := compression.DecompressStream(file)
	check(t, err)
	defer stream.Close()
	archive := tar.NewReader(stream)
	for {
		header, err := archive.Next()
		if err == io.EOF {
			t.Fatal("missing download trace")
		}
		check(t, err)
		if strings.TrimPrefix(header.Name, "./") == "download.trace" {
			if header.Typeflag != tar.TypeReg || header.Size > 64<<10 {
				t.Fatal("invalid download trace")
			}
			data, err := io.ReadAll(archive)
			check(t, err)
			return strings.Split(strings.TrimSuffix(string(data), "\n"), "\n")
		}
	}
}
