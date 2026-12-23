"""Package sbx in a clean, trusted public checkout with Python 3.11+.

Use a fresh disposable macOS 26 arm64 runner for all Homebrew operations.
Run each command below after `python3 -I scripts/bottle.py OWNER/REPO COMMIT`
with the full SHA of this checkout:

  tag [--before FILE]            Print the candidate tag, or nothing if the
                                 version is unchanged from the prior pyproject.
  source-url                     Download this HTTPS URL to ARCHIVE.
  prepare ARCHIVE                Write stdout to Formula/sbx.rb in a fresh
                                 tap clone of the commit, not this checkout.
  package ARCHIVE BUILD ASSETS   Create ASSETS with the release tar.gz,
                                 release JSON and SHA256SUMS. BUILD must
                                 contain only the two brew bottle outputs.
                                 Don't feed release JSON to brew bottle --merge.
  verify ARCHIVE ASSETS --local  Write stdout to the test tap for a local pour.
  verify ARCHIVE ASSETS          With a fresh download in the publishing job,
                                 print the release formula for review.

Use the lowercase OWNER/REPO tap name (omit a homebrew- or linuxbrew- prefix
on REPO). With no existing tap or sbx keg, clone the tested commit into
$(brew --repository)/Library/Taps/owner/homebrew-repo. After prepare, review
Formula/sbx.rb in the tap. If brew command trust succeeds, run
brew trust --formula TAP/sbx. Next, run
brew install --build-bottle TAP/sbx, then in an empty BUILD directory run
brew bottle --json --no-rebuild --root-url=https://github.com/OWNER/REPO/releases/download/vX.Y.Z TAP/sbx
Before publishing, remove only the keg just built, use the local formula,
run brew install --force-bottle TAP/sbx, check poured_from_bottle and run
brew test TAP/sbx. This script never runs Homebrew or publishes assets.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import tomllib


VERSION = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
CELLARS = {
    "any": ":any",
    "any_skip_relocation": ":any_skip_relocation",
    "/opt/homebrew/Cellar": '"/opt/homebrew/Cellar"',
}


def get_tap_name(repository):
    if not re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_.-]{1,100}", repository):
        raise ValueError("Expected a GitHub OWNER/REPO")
    owner, name = repository.lower().split("/")
    name = re.sub(r"^(?:home|linux)brew-", "", name)
    if len(owner) > 39 or name in ("", ".", ".."):
        raise ValueError("Invalid tap name")
    return f"{owner}/{name}"


def require_file(path):
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Expected a nonempty regular file: {path}")


def require_files(directory, *paths):
    if directory.is_symlink() or set(directory.iterdir()) != set(paths):
        raise ValueError(f"Unexpected contents or symlink: {directory}")
    for path in paths:
        require_file(path)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def get_project_version(path):
    version = tomllib.loads(path.read_text())["project"]["version"]
    if not re.fullmatch(VERSION, version):
        raise ValueError(f"Expected an X.Y.Z version in {path}")
    return version


def require_newer(version, previous):
    if tuple(map(int, version.split("."))) <= tuple(map(int, previous.split("."))):
        raise ValueError(f"The release must be newer than {previous}")


def split_formula(version):
    start = "  # Begin stable release (scripts/bottle.py)\n"
    end = "  # End stable release\n"
    text = Path("Formula/sbx.rb").read_text()
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError("Expected one stable release section in Formula/sbx.rb")
    prefix, release = text.split(start)
    previous, suffix = release.split(end)
    if previous:
        match = re.match(rf'  url "[^"\n]+/archive/[0-9a-f]{{40}}\.tar\.gz"\n  version "({VERSION})"\n', previous)
        if not match:
            raise ValueError("Unrecognized previous release in Formula/sbx.rb")
        require_newer(version, match[1])
    return prefix + start, end + suffix


def verify_build(build, name, version, root_url, asset):
    local = build / asset.name.replace("sbx-", "sbx--", 1)
    info = build / (local.name.removesuffix(".tar.gz") + ".json")
    require_files(build, local, info)
    records = json.loads(info.read_text())
    if list(records) != [name]:
        raise ValueError(f"Expected a single bottle for {name}")
    formula = records[name]["formula"]
    if formula["name"] != "sbx" or formula["pkg_version"] != version:
        raise ValueError("Wrong formula or package version")
    bottle = records[name]["bottle"]
    if bottle["root_url"] != root_url:
        raise ValueError("Unexpected bottle root URL")
    if type(bottle["rebuild"]) is not int or bottle["rebuild"] != 0 or list(bottle["tags"]) != ["arm64_tahoe"]:
        raise ValueError("Expected one arm64_tahoe bottle with --no-rebuild")
    tag = bottle["tags"]["arm64_tahoe"]
    if tag["filename"] != asset.name or tag["local_filename"] != local.name:
        raise ValueError("Unexpected bottle filename")
    digest = sha256(local)
    if tag["sha256"] != digest:
        raise ValueError("Bottle SHA256 mismatch")
    return local, bottle["cellar"], digest


def process_assets(args, name, version, source_url, source_digest):
    stem = f"sbx-{version}.arm64_tahoe.bottle"
    asset = args.assets / f"{stem}.tar.gz"
    metadata = args.assets / f"{stem}.json"
    checksums = args.assets / "SHA256SUMS"
    root_url = f"https://github.com/{args.repository}/releases/download/v{version}"
    if args.command == "package":
        local, cellar, digest = verify_build(args.build, name, version, root_url, asset)
    else:
        require_files(args.assets, asset, metadata, checksums)
        supplied = metadata.read_bytes()
        cellar = json.loads(supplied)["cellar"]
        digest = sha256(asset)
    # Only the cellar comes from the artifact. Reconstruct every other field
    # from the trusted checkout, release coordinates and actual file bytes.
    if cellar not in CELLARS:
        raise ValueError("Unexpected bottle cellar")
    release = {
        "formula": name, "version": version, "source_url": source_url, "source_sha256": source_digest,
        "root_url": root_url, "cellar": cellar, "filename": asset.name, "sha256": digest,
    }
    data = (json.dumps(release, indent=2) + "\n").encode()
    sums = f"{digest}  {asset.name}\n{hashlib.sha256(data).hexdigest()}  {metadata.name}\n".encode()
    if args.command == "package":
        args.assets.mkdir()
        shutil.copyfile(local, asset)
        metadata.write_bytes(data)
        checksums.write_bytes(sums)
        return
    if supplied != data or checksums.read_bytes() != sums:
        raise ValueError("Release metadata or checksums do not match the archive and bottle")
    if args.local:
        root_url = args.assets.resolve().as_uri()
    return (
        f'\n  bottle do\n    root_url "{root_url}"\n'
        f'    sha256 cellar: {CELLARS[cellar]}, arm64_tahoe: "{digest}"\n  end\n'
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("commit", metavar="COMMIT")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tag").add_argument("--before", type=Path)
    commands.add_parser("source-url")
    commands.add_parser("prepare").add_argument("archive", type=Path)
    package = commands.add_parser("package")
    package.add_argument("archive", type=Path)
    package.add_argument("build", type=Path)
    package.add_argument("assets", type=Path)
    verify = commands.add_parser("verify")
    verify.add_argument("archive", type=Path)
    verify.add_argument("assets", type=Path)
    verify.add_argument("--local", action="store_true", help="Point the bottle at assets for a test pour.")
    args = parser.parse_args()
    try:
        tap = get_tap_name(args.repository)
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit) or args.commit == "0" * 40:
            raise ValueError("Expected a full commit SHA")
        version = get_project_version(Path("pyproject.toml"))
        if args.command == "tag" and args.before:
            previous = get_project_version(args.before)
            if version == previous:
                return
            require_newer(version, previous)
        source_url = f"https://github.com/{args.repository}/archive/{args.commit}.tar.gz"
        if args.command == "source-url":
            print(source_url)
            return
        prefix, suffix = split_formula(version)
        if args.command == "tag":
            print(f"v{version}")
            return
        require_file(args.archive)
        source_digest = sha256(args.archive)
        stable = f'  url "{source_url}"\n  version "{version}"\n  sha256 "{source_digest}"\n'
        if args.command != "prepare":
            block = process_assets(args, f"{tap}/sbx", version, source_url, source_digest)
            if args.command == "package":
                return
            stable += block
        print(prefix + stable + suffix, end="")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
