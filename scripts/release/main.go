// Command release verifies a source release from a trusted checkout.
package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"regexp"
	"strings"
)

const (
	versionPath = "cmd/cli/VERSION"
	formulaPath = "Formula/sbx.rb"
)

var (
	validRepository = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}$`)
	commitPattern   = regexp.MustCompile(`^[0-9a-f]{40}$`)
)

func validCommit(sha string) bool {
	return commitPattern.MatchString(sha) && sha != strings.Repeat("0", 40)
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "release:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) != 1 || args[0] != "verify" && args[0] != "check" && args[0] != "publish" {
		return errors.New("usage: release check|verify|publish")
	}
	action := args[0]
	event := os.Getenv("GITHUB_EVENT_NAME")
	if action != "verify" && (os.Getenv("GITHUB_SERVER_URL") != "https://github.com" ||
		os.Getenv("GITHUB_REF") != "refs/heads/main" || event != "push" && event != "workflow_dispatch") {
		return errors.New("releases require a main push or manual run on GitHub.com")
	}
	token := os.Getenv("GH_TOKEN")
	if err := errors.Join(os.Unsetenv("GH_TOKEN"), os.Unsetenv("GITHUB_TOKEN")); err != nil {
		return err
	}
	if action == "publish" && (os.Getenv("GITHUB_ACTIONS") != "true" || token == "") {
		return errors.New("publication requires GitHub Actions and GH_TOKEN")
	}
	repo, commit := os.Getenv("GITHUB_REPOSITORY"), os.Getenv("GITHUB_SHA")
	_, name, _ := strings.Cut(repo, "/")
	if !validRepository.MatchString(repo) || name == "." || name == ".." || !validCommit(commit) {
		return errors.New("expected a GitHub OWNER/REPO and a full commit SHA")
	}
	head, err := gitOutput("rev-parse", "HEAD")
	if err != nil {
		return err
	}
	if head != commit+"\n" {
		return errors.New("checkout does not match the source commit")
	}
	if _, err := gitOutput("ls-files", "--error-unmatch", "--", versionPath, formulaPath); err != nil {
		return fmt.Errorf("cannot verify tracked release inputs: %w", err)
	}
	if _, err := gitOutput("diff", "--quiet", "HEAD", "--", versionPath, formulaPath); err != nil {
		return fmt.Errorf("cannot verify clean release inputs: %w", err)
	}
	data, err := readInput(versionPath)
	if err != nil {
		return err
	}
	version, err := parseVersion(string(data))
	if err != nil {
		return err
	}
	if action == "check" && event == "push" {
		increased, err := versionIncreased(version, os.Getenv("BEFORE"))
		if err != nil {
			return err
		}
		if !increased {
			return writeOutput("tag=\n")
		}
	}
	text, err := readInput(formulaPath)
	if err != nil {
		return err
	}
	prefix, suffix, err := splitFormula(string(text), version)
	if err != nil {
		return err
	}
	r := release{repo: repo, commit: commit, tag: "v" + version, url: "https://github.com/" + repo + "/archive/" + commit + ".tar.gz"}
	if action == "publish" && r.tag != os.Getenv("TAG") {
		return errors.New("selected tag does not match cmd/cli/VERSION")
	}
	if action == "check" {
		if err := r.checkRefs(false); err != nil {
			return err
		}
	}
	digest, err := downloadDigest(r.url)
	if err != nil {
		return err
	}
	if action == "check" {
		return writeOutput("tag=" + r.tag + "\nsource_sha256=" + digest + "\n")
	}
	formula := fmt.Sprintf("%s  url %q\n  version %q\n  sha256 %q\n%s", prefix, r.url, version, digest, suffix)
	if action == "verify" {
		_, err := fmt.Print(formula)
		return err
	}
	if digest != os.Getenv("SOURCE_SHA256") {
		return errors.New("source archive SHA-256 changed after the release check")
	}
	return r.publish(formula, digest, token)
}

func readInput(path string) ([]byte, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, fmt.Errorf("expected a regular release input at %s", path)
	}
	return os.ReadFile(path)
}

func versionIncreased(version, before string) (bool, error) {
	if !validCommit(before) {
		return false, errors.New("expected the commit before the push to main")
	}
	if _, err := gitOutput("fetch", "--no-tags", "--depth=1", "origin", before); err != nil {
		return false, err
	}
	// Only a successful empty tree lookup proves this is the first VERSION.
	entry, err := gitOutput("ls-tree", before, "--", versionPath)
	if err != nil || entry == "" {
		return false, err
	}
	if !strings.HasPrefix(entry, "100644 blob ") && !strings.HasPrefix(entry, "100755 blob ") {
		return false, errors.New("expected a regular cmd/cli/VERSION before the push")
	}
	text, err := gitOutput("show", before+":"+versionPath)
	if err != nil {
		return false, err
	}
	previous, err := parseVersion(text)
	if err != nil {
		return false, fmt.Errorf("before the push: %w", err)
	}
	if version == previous {
		return false, nil
	}
	if !isNewer(version, previous) {
		return false, fmt.Errorf("release must be newer than %s", previous)
	}
	return true, nil
}

func writeOutput(text string) error {
	file, err := os.OpenFile(os.Getenv("GITHUB_OUTPUT"), os.O_WRONLY|os.O_APPEND|os.O_CREATE, 0600)
	if err != nil {
		return err
	}
	_, err = file.WriteString(text)
	return errors.Join(err, file.Close())
}

type release struct {
	repo, commit, tag, url string
}

func (r release) checkRefs(tagCreated bool) error {
	refs, err := gitOutput("ls-remote", "--refs", "origin", "refs/heads/main", "refs/tags/"+r.tag)
	if err != nil {
		return err
	}
	main := r.commit + "\trefs/heads/main\n"
	var tag string
	if tagCreated {
		tag = r.commit + "\trefs/tags/" + r.tag + "\n"
	}
	if refs != main+tag && refs != tag+main {
		return fmt.Errorf("unexpected remote main or tag %s; refusing to publish", r.tag)
	}
	return nil
}

func (r release) publish(formula, digest, token string) error {
	if err := r.checkRefs(false); err != nil {
		return err
	}
	if err := os.WriteFile(formulaPath, []byte(formula), 0644); err != nil {
		return err
	}
	commit := exec.Command("git", "-c", "user.name=github-actions[bot]", "-c",
		"user.email=41898282+github-actions[bot]@users.noreply.github.com",
		"commit", "-m", "build: release sbx "+r.tag, "--", formulaPath)
	if err := commit.Run(); err != nil {
		return fmt.Errorf("commit formula: %w", err)
	}

	write := func(tool string, args ...string) error {
		cmd := exec.Command(tool, args...)
		cmd.Env = append(os.Environ(), "GH_TOKEN="+token)
		return cmd.Run()
	}
	// HEAD now contains the formula. The tag must point at the tested source.
	if err := write("gh", "api", "--method", "POST", "repos/"+r.repo+"/git/refs",
		"-f", "ref=refs/tags/"+r.tag, "-f", "sha="+r.commit); err != nil {
		return fmt.Errorf("create tag: %w", err)
	}
	if err := r.checkRefs(true); err != nil {
		return err
	}
	notes := fmt.Sprintf("Homebrew uses Go to build sbx from source on your Mac.\n\nSource: %s\n\nSHA-256: `%s`", r.url, digest)
	if err := write("gh", "release", "create", r.tag, "--repo", r.repo, "--verify-tag", "--title", r.tag, "--notes", notes); err != nil {
		return fmt.Errorf("create release: %w", err)
	}
	if err := r.checkRefs(true); err != nil {
		return err
	}
	if err := write("git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", "push", "origin", "HEAD:refs/heads/main"); err != nil {
		return fmt.Errorf("push formula: %w", err)
	}
	return nil
}

func gitOutput(args ...string) (string, error) {
	data, err := exec.Command("git", args...).Output()
	if err != nil {
		return "", fmt.Errorf("git %s: %w", args[0], err)
	}
	return string(data), nil
}

func downloadDigest(url string) (string, error) {
	cmd := exec.Command("curl", "--disable", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https", url)
	archive, err := cmd.StdoutPipe()
	if err != nil {
		return "", err
	}
	if err := cmd.Start(); err != nil {
		return "", fmt.Errorf("start curl: %w", err)
	}
	hash := sha256.New()
	size, readErr := io.Copy(hash, archive)
	if err := cmd.Wait(); err != nil {
		return "", fmt.Errorf("download source archive: %w", err)
	}
	if readErr != nil {
		return "", readErr
	}
	if size == 0 {
		return "", errors.New("expected a nonempty source archive")
	}
	return fmt.Sprintf("%x", hash.Sum(nil)), nil
}
