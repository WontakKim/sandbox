"""Run the release workflow from a trusted checkout with Python 3.11+.

check    Select the tag for a main push or manual run and write GITHUB_OUTPUT.
build    Build and test the bottle on a fresh GitHub-hosted Apple Silicon runner.
verify   Check RUNNER_TEMP/assets against a fresh source download and print the formula.
publish  Verify the assets, then create the tag, release and formula-only update.

All commands use GITHUB_REPOSITORY, GITHUB_SHA and RUNNER_TEMP. For offline
verification with an existing archive, use scripts/bottle.py instead.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True).rstrip("\n")


class Release:
    def __init__(self, work, assets):
        self.repository = os.environ["GITHUB_REPOSITORY"]
        self.commit = os.environ["GITHUB_SHA"]
        self.work = work
        self.assets = assets

    def bottle(self, *args):
        script = Path(__file__).with_name("bottle.py")
        command = [sys.executable, "-I", script, self.repository, self.commit, *args]
        return subprocess.check_output(command, text=True)

    def check_refs(self, tag, *, created=False):
        main = "refs/heads/main"
        ref = f"refs/tags/{tag}"
        expected = {f"{self.commit}\t{main}"}
        if created:
            expected.add(f"{self.commit}\t{ref}")
        elif output("git", "rev-parse", "HEAD") != self.commit:
            raise SystemExit("The checkout does not match the tested commit.")
        refs = output("git", "ls-remote", "--refs", "origin", main, ref)
        if set(refs.splitlines()) != expected:
            raise SystemExit(f"Unexpected remote main or tag {tag}; refusing to publish.")

    def execute(self, command):
        token = os.environ.pop("GH_TOKEN", None)
        if command == "verify":
            print(self.verify(), end="")
            return
        if (
            os.environ["GITHUB_SERVER_URL"] != "https://github.com"
            or os.environ["GITHUB_REF"] != "refs/heads/main"
            or os.environ["GITHUB_EVENT_NAME"] not in ("push", "workflow_dispatch")
        ):
            raise SystemExit("Releases require a main push or manual run on GitHub.com.")
        if command == "check":
            self.check()
            return
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise SystemExit("Build and publication require GitHub Actions.")
        tag = self.bottle("tag").strip()
        if tag != os.environ["TAG"]:
            raise SystemExit("The selected tag does not match the project version.")
        if command == "build":
            self.build(tag)
        elif command == "publish":
            if not token:
                raise SystemExit("Publication requires GH_TOKEN.")
            self.publish(tag, token)

    def check(self):
        args = []
        if os.environ["GITHUB_EVENT_NAME"] == "push":
            before = os.environ["BEFORE"]
            if not re.fullmatch(r"[0-9a-f]{40}", before) or before == "0" * 40:
                raise SystemExit("Expected the commit before the push to main.")
            run("git", "fetch", "--no-tags", "--depth=1", "origin", before)
            project = self.work / "before.toml"
            with project.open("xb") as file:
                run("git", "show", f"{before}:pyproject.toml", stdout=file)
            args = ["--before", project]
        tag = self.bottle("tag", *args).strip()
        if tag:
            self.check_refs(tag)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as file:
            print(f"tag={tag}", file=file)

    def download_source(self):
        url = self.bottle("source-url").strip()
        archive = self.work / "commit.tar.gz"
        run("curl", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
            "--output", archive, url)
        return archive

    def build(self, tag):
        if (os.environ["RUNNER_KIND"] != "github-hosted" or os.environ["RUNNER_OS"] != "macOS"
                or os.environ["RUNNER_ARCH"] != "ARM64"):
            raise SystemExit("Packaging requires a fresh GitHub-hosted Apple Silicon runner.")
        archive = self.download_source()
        run("brew", "update")
        os.environ.update(HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_AUTOREMOVE="1")
        tap = re.sub(r"/(?:home|linux)brew-", "/", self.repository.lower())
        owner, name = tap.split("/")
        formula = f"{tap}/sbx"
        tap_dir = Path(output("brew", "--repository")) / "Library/Taps" / owner / f"homebrew-{name}"
        keg = Path(output("brew", "--cellar")) / "sbx"
        if os.path.lexists(tap_dir) or os.path.lexists(keg):
            raise SystemExit("Refusing to reuse an existing tap or sbx keg.")
        run("git", "clone", "--depth=1", "--branch", "main", f"https://github.com/{self.repository}.git", tap_dir)
        head = output("git", "rev-parse", "HEAD")
        if head != self.commit or output("git", "-C", tap_dir, "rev-parse", "HEAD") != head:
            raise SystemExit("The tap does not match the tested commit.")

        recipe = tap_dir / "Formula/sbx.rb"
        recipe.write_text(self.bottle("prepare", archive))
        if subprocess.run(["brew", "command", "trust"], capture_output=True).returncode == 0:
            run("brew", "trust", "--formula", formula)
        run("brew", "install", "--build-bottle", formula)
        build = self.work / "build"
        build.mkdir()
        url = f"https://github.com/{self.repository}/releases/download/{tag}"
        run("brew", "bottle", "--json", "--no-rebuild", f"--root-url={url}", formula, cwd=build)
        self.bottle("package", archive, build, self.assets)

        run("brew", "uninstall", formula)
        recipe.write_text(self.bottle("verify", archive, self.assets, "--local"))
        run("brew", "install", "--force-bottle", formula)
        found, = json.loads(output("brew", "info", "--json=v2", formula))["formulae"]
        installed, = found["installed"]
        if installed["version"] != tag[1:] or installed["poured_from_bottle"] is not True:
            raise SystemExit("Homebrew did not install the expected bottle.")
        run("brew", "test", formula)
        if not re.match(r"^container CLI version 1\.8\.0( |$)", output("container", "--version")):
            raise SystemExit("Expected Container 1.8.0.")
        run("sbx", "images")

    def verify(self):
        return self.bottle("verify", self.download_source(), self.assets)

    def publish(self, tag, token):
        formula = self.verify()
        files = sorted(self.assets.iterdir())
        self.check_refs(tag)
        recipe = Path("Formula/sbx.rb")
        recipe.write_text(formula)
        run("git", "-c", "user.name=github-actions[bot]", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", f"build: release sbx {tag}", "--", recipe)

        # HEAD now includes the formula update. The tag belongs on the tested commit.
        credentials = dict(os.environ, GH_TOKEN=token)
        run("gh", "api", "--method", "POST", f"repos/{self.repository}/git/refs",
            "-f", f"ref=refs/tags/{tag}", "-f", f"sha={self.commit}", env=credentials)
        self.check_refs(tag, created=True)
        run("gh", "release", "create", tag, "--repo", self.repository, "--verify-tag", "--title", tag,
            "--notes", "Homebrew bottle for Apple Silicon on macOS 26.", *files, env=credentials)
        self.check_refs(tag, created=True)
        run("git", "-c", "credential.helper=!gh auth git-credential", "push", "origin", "HEAD:refs/heads/main",
            env=credentials)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "build", "verify", "publish"))
    args = parser.parse_args()
    try:
        temp = Path(os.environ["RUNNER_TEMP"])
        with tempfile.TemporaryDirectory(dir=temp) as work:
            Release(Path(work), temp / "assets").execute(args.command)
    except subprocess.CalledProcessError as error:
        print(f"{error.cmd[0]} failed with exit status {error.returncode}", file=sys.stderr)
        sys.exit(error.returncode)
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
