"""Publish a source release from a trusted checkout with Python 3.11+.

check    Select the tag and hash the commit archive for the publish job.
verify   Download the archive and print the proposed formula without writing it.
publish  Recheck the source, tag the commit, create the release and update the tap.

All commands use GITHUB_REPOSITORY and GITHUB_SHA.
"""

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import tomllib


VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
FORMULA = Path("Formula/sbx.rb")


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True).rstrip("\n")


def get_version(path):
    version = tomllib.loads(path.read_text())["project"]["version"]
    if not isinstance(version, str) or not re.fullmatch(VERSION, version):
        raise ValueError(f"Expected an X.Y.Z version in {path}")
    return version


def require_newer(version, previous):
    if tuple(map(int, version.split("."))) <= tuple(map(int, previous.split("."))):
        raise ValueError(f"The release must be newer than {previous}")


def split_formula(version):
    start = "  # Begin stable release (scripts/release.py)\n"
    end = "  # End stable release\n"
    text = FORMULA.read_text()
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError("Expected one stable release section in Formula/sbx.rb")
    prefix, release = text.split(start)
    previous, suffix = release.split(end)
    if previous:
        match = re.fullmatch(
            rf'  url "[^"\n]+/archive/[0-9a-f]{{40}}\.tar\.gz"\n  version "({VERSION})"\n  sha256 "[0-9a-f]{{64}}"\n',
            previous,
        )
        if not match:
            raise ValueError("Unrecognized previous release in Formula/sbx.rb")
        require_newer(version, match[1])
    return prefix + start, end + suffix


class Release:
    def __init__(self, work):
        self.repository = os.environ["GITHUB_REPOSITORY"]
        self.commit = os.environ["GITHUB_SHA"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", self.repository) or (
            self.repository.split("/")[1] in (".", "..")
        ):
            raise ValueError("Expected a GitHub OWNER/REPO")
        if not re.fullmatch(r"[0-9a-f]{40}", self.commit) or self.commit == "0" * 40:
            raise ValueError("Expected a full commit SHA")
        self.work = work
        self.version = get_version(Path("pyproject.toml"))
        self.tag = f"v{self.version}"
        self.source_url = f"https://github.com/{self.repository}/archive/{self.commit}.tar.gz"

    def check_refs(self, *, created=False):
        main = "refs/heads/main"
        ref = f"refs/tags/{self.tag}"
        expected = {f"{self.commit}\t{main}"}
        if created:
            expected.add(f"{self.commit}\t{ref}")
        refs = output("git", "ls-remote", "--refs", "origin", main, ref)
        if set(refs.splitlines()) != expected:
            raise SystemExit(f"Unexpected remote main or tag {self.tag}; refusing to publish.")

    def execute(self, command):
        token = os.environ.pop("GH_TOKEN", None)
        if output("git", "rev-parse", "HEAD") != self.commit:
            raise SystemExit("The checkout does not match the source commit.")
        if command == "verify":
            print(self.prepare_formula(self.download_digest()), end="")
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
        if os.environ.get("GITHUB_ACTIONS") != "true" or not token:
            raise SystemExit("Publication requires GitHub Actions and GH_TOKEN.")
        if self.tag != os.environ["TAG"]:
            raise SystemExit("The selected tag does not match the project version.")
        self.publish(token)

    def check(self):
        if os.environ["GITHUB_EVENT_NAME"] == "push":
            before = os.environ["BEFORE"]
            if not re.fullmatch(r"[0-9a-f]{40}", before) or before == "0" * 40:
                raise SystemExit("Expected the commit before the push to main.")
            run("git", "fetch", "--no-tags", "--depth=1", "origin", before)
            project = self.work / "before.toml"
            with project.open("xb") as file:
                run("git", "show", f"{before}:pyproject.toml", stdout=file)
            previous = get_version(project)
            if self.version == previous:
                with Path(os.environ["GITHUB_OUTPUT"]).open("a") as file:
                    print("tag=", file=file)
                return
            require_newer(self.version, previous)
        split_formula(self.version)
        self.check_refs()
        digest = self.download_digest()
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as file:
            print(f"tag={self.tag}", file=file)
            print(f"source_sha256={digest}", file=file)

    def download_digest(self):
        archive = self.work / "commit.tar.gz"
        run("curl", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
            "--output", archive, self.source_url)
        if archive.is_symlink() or not archive.is_file() or not archive.stat().st_size:
            raise ValueError("Expected a nonempty source archive")
        with archive.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()

    def prepare_formula(self, digest):
        prefix, suffix = split_formula(self.version)
        stable = f'  url "{self.source_url}"\n  version "{self.version}"\n  sha256 "{digest}"\n'
        return prefix + stable + suffix

    def publish(self, token):
        digest = self.download_digest()
        if digest != os.environ["SOURCE_SHA256"]:
            raise SystemExit("The source archive SHA-256 changed after the release check.")
        formula = self.prepare_formula(digest)
        self.check_refs()
        FORMULA.write_text(formula)
        run("git", "-c", "user.name=github-actions[bot]", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", f"build: release sbx {self.tag}", "--", FORMULA)

        # HEAD now includes the formula update. The tag belongs on the source commit.
        credentials = dict(os.environ, GH_TOKEN=token)
        run("gh", "api", "--method", "POST", f"repos/{self.repository}/git/refs",
            "-f", f"ref=refs/tags/{self.tag}", "-f", f"sha={self.commit}", env=credentials)
        self.check_refs(created=True)
        run("gh", "release", "create", self.tag, "--repo", self.repository, "--verify-tag", "--title", self.tag,
            "--notes", "Homebrew builds sbx from source with Swift 6.2 or later from the Command Line Tools or Xcode.\n\n"
            f"Source: {self.source_url}\n\nSHA-256: `{digest}`", env=credentials)
        self.check_refs(created=True)
        run("git", "-c", "credential.helper=!gh auth git-credential", "push", "origin", "HEAD:refs/heads/main",
            env=credentials)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("check", "verify", "publish"))
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as work:
            Release(Path(work)).execute(args.command)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"{error.cmd[0]} failed with exit status {error.returncode}") from None
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
