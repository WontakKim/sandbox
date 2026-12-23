import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "Example-Org/Sandbox"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
SOURCE_URL = f"https://github.com/Example-Org/Sandbox/archive/{COMMIT}.tar.gz"
ROOT_URL = "https://github.com/Example-Org/Sandbox/releases/download/v1.2.9"
FULL_NAME = "example-org/sandbox/sbx"
ASSET = "sbx-1.2.9.arm64_tahoe.bottle.tar.gz"
METADATA = "sbx-1.2.9.arm64_tahoe.bottle.json"


class BottleFixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "pyproject.toml"
        self.project.write_text('[project]\nversion = "1.2.9"\n')
        self.source = self.root / "source.tar.gz"
        self.source.write_bytes(b"source archive\x00")
        self.formula = self.root / "Formula/sbx.rb"
        self.formula.parent.mkdir()
        # Exercise the initial release even after the repository publishes a bottle.
        formula = (ROOT / "Formula/sbx.rb").read_text()
        self.initial = re.sub(r"(# Begin stable release.*?\n).*?(  # End stable release)", r"\1\2", formula, flags=re.S)
        self.formula.write_text(self.initial)
        self.build = self.root / "build"
        self.build.mkdir()
        self.assets = self.root / "release assets"

    def bottle(self, *args, repository=REPOSITORY, commit=COMMIT):
        return subprocess.run(
            [sys.executable, "-I", ROOT / "scripts/bottle.py", repository, commit, *args],
            cwd=self.root, capture_output=True, text=True,
        )

    def brew_output(self, version="1.2.9", cellar="any"):
        # Homebrew writes two dashes locally but requests a single dash from root_url.
        stem = f"{version}.arm64_tahoe.bottle"
        self.local = self.build / f"sbx--{stem}.tar.gz"
        self.local.write_bytes(b"synthetic bottle\x00" + version.encode())
        self.info = self.build / f"sbx--{stem}.json"
        self.record = {
            "formula": {"name": "sbx", "pkg_version": version, "tap_git_remote": "file:///private/tap"},
            "bottle": {
                "root_url": f"https://github.com/{REPOSITORY}/releases/download/v{version}",
                "cellar": cellar, "rebuild": 0,
                "tags": {"arm64_tahoe": {
                    "filename": f"sbx-{stem}.tar.gz", "local_filename": self.local.name,
                    "sha256": hashlib.sha256(self.local.read_bytes()).hexdigest(),
                }},
            },
        }
        self.info.write_text(json.dumps({FULL_NAME: self.record}))

    def package(self, cellar="any", version="1.2.9", commit=COMMIT):
        self.brew_output(version, cellar)
        result = self.bottle("package", self.source, self.build, self.assets, commit=commit)
        self.assertEqual(result.returncode, 0, result.stderr)


class BottleCase(BottleFixture):
    def test_package_uses_brew_asset_name_and_hashes_release_files(self):
        self.brew_output()
        inputs = {path: path.read_bytes() for path in self.build.iterdir()}
        result = self.bottle("package", self.source, self.build, self.assets)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.assets / ASSET).read_bytes(), inputs[self.local])
        metadata = (self.assets / METADATA).read_text()
        self.assertNotIn("file:///private/tap", metadata)
        self.assertEqual(json.loads(metadata), {
            "formula": FULL_NAME, "version": "1.2.9", "source_url": SOURCE_URL,
            "source_sha256": hashlib.sha256(self.source.read_bytes()).hexdigest(),
            "root_url": ROOT_URL, "cellar": "any", "filename": ASSET,
            "sha256": hashlib.sha256(inputs[self.local]).hexdigest(),
        })
        self.assertCountEqual((self.assets / "SHA256SUMS").read_text().splitlines(), [
            f"{hashlib.sha256((self.assets / name).read_bytes()).hexdigest()}  {name}" for name in (ASSET, METADATA)
        ])
        self.assertEqual({path: path.read_bytes() for path in self.build.iterdir()}, inputs)

    def test_verify_reconstructs_the_stable_formula_with_the_actual_cellar_and_digests(self):
        for cellar, cellar_pattern in (
            ("any", "cellar: :any, "),
            ("any_skip_relocation", "cellar: :any_skip_relocation, "),
            ("/opt/homebrew/Cellar", '(?:cellar: "/opt/homebrew/Cellar", )?'),
        ):
            with self.subTest(cellar=cellar):
                self.assets = self.root / Path(cellar).name
                self.package(cellar)
                self.formula.write_text(self.initial.replace("  def install", "  # trusted checkout\n  def install"))
                result = self.bottle("verify", self.source, self.assets)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'url "{SOURCE_URL}"', result.stdout)
                self.assertIn(f'sha256 "{hashlib.sha256(self.source.read_bytes()).hexdigest()}"', result.stdout)
                self.assertIn(f'root_url "{ROOT_URL}"', result.stdout)
                digest = hashlib.sha256(self.local.read_bytes()).hexdigest()
                self.assertRegex(result.stdout, rf'(?m)^\s*sha256 {cellar_pattern}arm64_tahoe: "{digest}"\s*$')
                self.assertIn("  head " + self.formula.read_text().split("  head ")[1], result.stdout)

    def assert_stable_fields(self, initial, formula, expected):
        start = "  # Begin stable release (scripts/bottle.py)\n"
        end = "  # End stable release\n"
        prefix, rest = formula.split(start)
        stable, suffix = rest.split(end)
        self.assertEqual(prefix + start + end + suffix, initial)
        fields = [line.strip() for line in stable.splitlines()
                  if re.match(r"\s*(url|version|sha256|bottle|root_url)\b", line)]
        self.assertCountEqual(fields, expected)

    def test_successive_release_replaces_the_entire_previous_release(self):
        self.package()
        first = self.bottle("verify", self.source, self.assets)
        self.assertEqual(first.returncode, 0, first.stderr)
        note = f"# Release 1.2.9 ({COMMIT}) introduced the bottle do block.\n"
        self.formula.write_text(note + first.stdout)
        self.project.write_text('[project]\nversion = "1.2.10"\n')
        self.source.write_bytes(b"new source archive")
        self.assets = self.root / "next"
        self.build = self.root / "next-build"
        self.build.mkdir()
        next_commit = "a" * 40
        prepared = self.bottle("prepare", self.source, commit=next_commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        source_fields = [
            f'url "https://github.com/{REPOSITORY}/archive/{next_commit}.tar.gz"',
            'version "1.2.10"',
            f'sha256 "{hashlib.sha256(self.source.read_bytes()).hexdigest()}"',
        ]
        self.assert_stable_fields(note + self.initial, prepared.stdout, source_fields)
        self.package(version="1.2.10", commit=next_commit)
        result = self.bottle("verify", self.source, self.assets, commit=next_commit)
        self.assertEqual(result.returncode, 0, result.stderr)
        digest = hashlib.sha256(self.local.read_bytes()).hexdigest()
        self.assert_stable_fields(note + self.initial, result.stdout, [
            *source_fields,
            "bottle do",
            f'root_url "https://github.com/{REPOSITORY}/releases/download/v1.2.10"',
            f'sha256 cellar: :any, arm64_tahoe: "{digest}"',
        ])

    def test_local_pour_changes_only_the_bottle_root(self):
        self.package()
        published = self.bottle("verify", self.source, self.assets)
        local = self.bottle("verify", self.source, self.assets, "--local")
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertEqual(local.returncode, 0, local.stderr)
        self.assertEqual(local.stdout, published.stdout.replace(ROOT_URL, self.assets.resolve().as_uri()))

    def test_verify_rejects_changed_source_bottle_or_manifest(self):
        self.package()
        for path in (self.source, self.assets / ASSET, self.assets / "SHA256SUMS"):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                path.write_bytes(original + b"changed")
                result = self.bottle("verify", self.source, self.assets)
                path.write_bytes(original)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_verify_rejects_linked_and_extra_assets(self):
        self.package()
        asset = self.assets / ASSET
        with self.subTest("link"):
            asset.unlink()
            asset.symlink_to(self.local)
            self.assert_rejected("verify", self.source, self.assets)
        asset.unlink()
        asset.write_bytes(self.local.read_bytes())
        (self.assets / "sbx.rb").write_text("untrusted")
        self.assert_rejected("verify", self.source, self.assets)

    def test_verify_rejects_untrusted_metadata_even_with_matching_checksums(self):
        self.package()
        metadata = self.assets / METADATA
        original = json.loads(metadata.read_bytes())
        for change in ({"filename": "../other"}, {"root_url": "file:///other"}, {"cellar": "#{bad}"},
                       {"sha256": "b" * 64}, {"source_sha256": "0" * 64}, {"ruby": "other"}):
            with self.subTest(change=change):
                metadata.write_text(json.dumps(original | change, indent=2) + "\n")
                (self.assets / "SHA256SUMS").write_text("".join(
                    f"{hashlib.sha256((self.assets / name).read_bytes()).hexdigest()}  {name}\n"
                    for name in (ASSET, METADATA)
                ))
                result = self.assert_rejected("verify", self.source, self.assets)
                self.assertNotIn("#{bad}", result.stderr)

    def test_rejects_mismatched_or_unsafe_brew_metadata_before_creating_assets(self):
        self.brew_output()
        bottle = self.record["bottle"]
        tag = bottle["tags"]["arm64_tahoe"]
        for index, (section, key, value) in enumerate((
            (self.record["formula"], "name", "other"),
            (self.record["formula"], "pkg_version", "1.2.10"),
            (bottle, "root_url", ROOT_URL + "/other"),
            (bottle, "cellar", 'any, bad: "injected"'),
            (bottle, "rebuild", 1),
            (bottle, "rebuild", False),
            (bottle, "tags", {"tahoe": tag}),
            (bottle, "tags", {"tahoe": tag, "arm64_tahoe": tag}),
            (tag, "filename", self.local.name),
            (tag, "filename", "../" + ASSET),
            (tag, "local_filename", str(self.local)),
            (tag, "sha256", "0" * 64),
        )):
            with self.subTest(key=key, value=value):
                original = section[key]
                section[key] = value
                self.info.write_text(json.dumps({FULL_NAME: self.record}))
                section[key] = original
                output = self.root / f"output-{index}"
                self.assert_rejected("package", self.source, self.build, output)
                self.assertFalse(output.exists())

    def test_homebrew_repository_prefix_is_not_part_of_the_tap_name(self):
        self.brew_output()
        repository = "Example-Org/homebrew-Sandbox"
        self.record["bottle"]["root_url"] = ROOT_URL.replace(REPOSITORY, repository)
        self.info.write_text(json.dumps({FULL_NAME: self.record}))
        result = self.bottle("package", self.source, self.build, self.assets, repository=repository)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_requires_one_formula_from_the_requested_tap(self):
        self.brew_output()
        other = {"other/tap/sbx": self.record}
        for index, data in enumerate(("not JSON", "[]", json.dumps(other), json.dumps({FULL_NAME: self.record, **other}))):
            with self.subTest(index=index):
                self.info.write_text(data)
                self.assert_rejected("package", self.source, self.build, self.assets)
                self.assertFalse(self.assets.exists())

    def test_rejects_unexpected_files_and_links_in_the_build(self):
        self.brew_output()
        for path in (self.local, self.info):
            with self.subTest(name=path.name):
                original = path.rename(self.root / path.name)
                path.symlink_to(original)
                try:
                    self.assert_rejected("package", self.source, self.build, self.root / path.stem)
                finally:
                    path.unlink()
                    original.rename(path)
        indirect = self.root / "indirect"
        indirect.symlink_to(self.build)
        with self.subTest(name=indirect.name):
            self.assert_rejected("package", self.source, indirect, self.root / "out")
        (self.build / "other.bottle.json").touch()
        self.assert_rejected("package", self.source, self.build, self.assets)

    def test_never_overwrites_an_existing_destination(self):
        self.brew_output()
        self.assets.mkdir()
        existing = self.assets / ASSET
        existing.write_bytes(b"untouched")
        self.assert_rejected("package", self.source, self.build, self.assets)
        self.assertEqual(existing.read_bytes(), b"untouched")

    def test_prepare_first_release_without_changing_the_checkout(self):
        result = self.bottle("prepare", self.source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_stable_fields(self.initial, result.stdout, [
            f'url "{SOURCE_URL}"',
            'version "1.2.9"',
            f'sha256 "{hashlib.sha256(self.source.read_bytes()).hexdigest()}"',
        ])
        self.assertEqual(self.formula.read_text(), self.initial)

    def test_rejects_empty_or_indirect_source_files(self):
        link = self.root / "link"
        link.symlink_to(self.source)
        empty = self.root / "empty"
        empty.touch()
        for archive in (link, empty):
            with self.subTest(archive=archive):
                self.assert_rejected("prepare", archive)

    def test_rejects_reuse_and_downgrade(self):
        previous = self.bottle("prepare", self.source)
        self.assertEqual(previous.returncode, 0, previous.stderr)
        self.formula.write_text(previous.stdout)
        self.source.write_bytes(b"different archive")
        for version in ("1.2.9", "1.2.8"):
            with self.subTest(version=version):
                self.project.write_text(f'[project]\nversion = "{version}"\n')
                self.assert_rejected("prepare", self.source)

    def test_rejects_a_missing_ambiguous_or_unknown_release_section(self):
        unknown = self.initial.replace("  # End stable release", "  version 'old'\n  # End stable release")
        for formula in ("", self.initial * 2, unknown):
            with self.subTest(size=len(formula)):
                self.formula.write_text(formula)
                self.assert_rejected("prepare", self.source)
                self.assertEqual(self.formula.read_text(), formula)

    def test_tag_uses_the_unreleased_project_version(self):
        result = self.bottle("tag")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "v1.2.9")
        previous = self.bottle("prepare", self.source)
        self.assertEqual(previous.returncode, 0, previous.stderr)
        self.formula.write_text(previous.stdout)
        self.assert_rejected("tag")

    def test_push_selects_a_tag_only_for_a_version_increase(self):
        before = self.root / "before.toml"
        before.write_text(self.project.read_text())
        self.project.write_text('[project]\nversion = "1.2.9"\nname = "other"\n')
        unchanged = self.bottle("tag", "--before", before)
        self.assertEqual(unchanged.returncode, 0, unchanged.stderr)
        self.assertEqual(unchanged.stdout, "")
        self.project.write_text('[project]\nversion = "1.2.10"\n')
        increased = self.bottle("tag", "--before", before)
        self.assertEqual(increased.returncode, 0, increased.stderr)
        self.assertEqual(increased.stdout.strip(), "v1.2.10")

    def test_push_rejects_downgrades_and_missing_or_invalid_previous_versions(self):
        before = self.root / "before.toml"
        self.assert_rejected("tag", "--before", before)
        for version in ("1.2.10", "1.2.08", "1.2", "1.2.8-rc1"):
            with self.subTest(version=version):
                before.write_text(f'[project]\nversion = "{version}"\n')
                self.assert_rejected("tag", "--before", before)

    def test_source_url(self):
        result = self.bottle("source-url")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), SOURCE_URL)

    def assert_rejected(self, *args, **options):
        result = self.bottle(*args, **options)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_rejects_invalid_repository_names(self):
        for repository in ("owner", "../repo", "a/homebrew-..", "a/b/other", 'a/b"', "a/#{code}"):
            with self.subTest(repository=repository):
                self.assert_rejected("source-url", repository=repository)

    def test_rejects_invalid_source_commits(self):
        for commit in ("", "main", "v1.2.9", COMMIT[:12], "0" * 40, "g" * 40, COMMIT + "/.."):
            with self.subTest(commit=commit):
                self.assert_rejected("source-url", commit=commit)

    def test_verify_rejects_commit_or_version_mismatch(self):
        self.package()
        self.assert_rejected("verify", self.source, self.assets, commit="a" * 40)
        self.project.write_text('[project]\nversion = "1.2.10"\n')
        self.assert_rejected("verify", self.source, self.assets)

    def test_rejects_non_release_versions(self):
        for version in ("v1.2.9", "01.2.9", "1.2", "1.2.9-rc1", "1.２.9", "1.2.9/.."):
            with self.subTest(version=version):
                self.project.write_text(f'[project]\nversion = "{version}"\n')
                self.assert_rejected("source-url")
