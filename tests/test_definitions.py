from contextlib import redirect_stderr, redirect_stdout, suppress
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sbx.cli import list_images
from sbx.image.definitions import _iter_instructions, load_definition, load_workspace_definition, validate_recipe
from fixtures import simulate_owner


# These release pins are independent of the recipes under test.
AGENT_PINS = {
    "claude": (
        "https://downloads.claude.ai/claude-code-releases/2.1.352/linux-arm64/claude",
        "c8cb45c2b0d99c8ff8c8d5c82bee3164a367da500de74635afb656278edf8588",
    ),
    "codex": (
        "https://releases.openai.com/codex/releases/0.179.0/codex-package-aarch64-unknown-linux-musl.tar.gz",
        "2e03124a73bd05e332fca1d82beccdcdc05890ec3629fba919aa4044bec7d179",
    ),
    "pi": (
        "https://github.com/earendil-works/pi/releases/download/v1.12.0/pi-linux-arm64.tar.gz",
        "5c3c02ebf6df79153b7dba9642b57f42868e00bc6439f43c258b80bb6ac270b7",
    ),
}


def download_command(recipe):
    mount = "RUN --mount=type=secret,id=sbx-download-ca "
    command, = (line.removeprefix(mount) for line in _iter_instructions(recipe) if line.startswith(mount))
    return command


class DefinitionTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.images = self.home / ".sbx/images"
        self.project = root / "project"
        self.project.mkdir()
        self.write_container("print('[]')")
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))

    def write_container(self, response):
        container = self.project / "container"
        container.write_text(
            f"#!{sys.executable} -I\nimport json, sys\n"
            "with open('called', 'a') as log:\n    print(json.dumps(sys.argv[1:]), file=log)\n"
            f"{response}\n"
        )
        container.chmod(0o755)

    def assert_image_query(self):
        log = self.project / "called"
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [
            ["image", "list", "--format", "json"],
        ])
        log.unlink()

    def cli(self, *arguments):
        return subprocess.run(
            [shutil.which("sbx"), *arguments], cwd=self.project,
            env={"HOME": str(self.home), "PATH": str(self.project)},
            capture_output=True, text=True, timeout=5,
        )

    def test_inventory_uses_packaged_definitions_without_setup(self):
        local = self.project / "images/untrusted"
        local.mkdir(parents=True)
        (local / "Containerfile").write_text("FROM ubuntu:24.04\n")
        references = [
            "docker.io/sbx/ubuntu:latest", "sbx/claude:latest", "example.org/sbx/codex:latest",
            "docker.io/sbx/codex:" + "a" * 32, "sbx/sbx-trust:" + "b" * 64 + "-" + "c" * 32,
            "sbx/codex:latest-old", "sbx/unrelated:latest",
        ]
        rows = [{"configuration": {"name": reference}} for reference in references]
        self.write_container(f"print(json.dumps({rows!r}))")
        result = self.cli("images")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual([line.split(maxsplit=2) for line in result.stdout.splitlines()], [
            ["IMAGE", "SOURCE", "STATUS"],
            ["ubuntu", "builtin", "unknown"],
            ["claude", "builtin", "unknown"],
            ["codex", "builtin", "not built"],
            ["pi", "builtin", "not built"],
        ])
        self.assert_image_query()
        self.assertFalse(self.images.parent.exists())

    def test_inventory_aligns_long_user_names_in_sorted_order(self):
        long_name = "z" * 63
        self.write_recipe(long_name)
        self.write_recipe("dev")
        result = self.cli("images")
        self.assertEqual(result.returncode, 0, result.stderr)
        header, *lines = result.stdout.splitlines()
        self.assertEqual([line.split()[0] for line in lines], ["ubuntu", "claude", "codex", "pi", "dev", long_name])
        for line in lines:
            name, source, status = line.split(maxsplit=2)
            self.assertEqual(line.index(source), header.index("SOURCE"))
            self.assertEqual(line.index(status), header.index("STATUS"))
            self.assertEqual(status, "not built")
        self.assert_image_query()

    def test_inventory_warns_instead_of_claiming_absence_when_lookup_fails(self):
        self.write_recipe("dev")
        for response in (
            "print('[]'); sys.exit('service unavailable')", "print('not json')", "print('{}')", "print('[{}]')",
            'print(\'[{"configuration": {"name": null}}]\')', None,
        ):
            with self.subTest(response=response):
                if response is None:
                    (self.project / "container").unlink()
                else:
                    self.write_container(response)
                result = self.cli("images")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("container", result.stderr.lower())
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual([line.split() for line in result.stdout.splitlines()[1:]], [
                    ["ubuntu", "builtin", "unknown"], ["claude", "builtin", "unknown"],
                    ["codex", "builtin", "unknown"], ["pi", "builtin", "unknown"], ["dev", "global", "unknown"],
                ])
                if response is not None:
                    self.assert_image_query()

    def test_missing_packaged_recipes_are_not_listed_as_available(self):
        output, errors = StringIO(), StringIO()
        with (patch("sbx.image.definitions.PACKAGED", self.project), patch.dict(os.environ, PATH="/nonexistent"),
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(list_images(), 1)
        self.assertIn("codex", errors.getvalue())
        self.assertNotIn("codex", output.getvalue())

    def test_images_help_explains_local_tags_without_querying_container(self):
        result = self.cli("images", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(":latest", result.stdout)
        for term in ("workspace", "ready", "outdated", "building", "unknown", "json"):
            self.assertIn(term, result.stdout.lower())
        self.assertFalse((self.project / "called").exists())

    def test_images_does_not_forward_arguments(self):
        (self.project / "images").mkdir()
        self.assertNotEqual(self.cli("images", ".").returncode, 0)
        self.assertFalse((self.project / "called").exists())

    def write_recipe(self, name, recipe=b"FROM sbx/codex:latest\n"):
        directory = self.images / name
        directory.mkdir(parents=True)
        path = directory / "Containerfile"
        path.write_bytes(recipe)
        return path

    def test_selection_returns_exact_recipe_and_managed_parent(self):
        recipe = (
            b"# codex with Java\nFROM sbx/codex:latest\nUSER root\n"
            b"RUN apt-get update && apt-get install -y --no-install-recommends openjdk-21-jdk \\\n"
            b"    && rm -rf /var/lib/apt/lists/*\nUSER sandbox\n"
        )
        path = self.write_recipe("java", recipe)
        definition = load_definition("java")
        path.write_bytes(b"FROM ubuntu:24.04\n")
        self.assertEqual(definition.recipe, recipe)
        self.assertEqual(definition.parent, "codex")
        self.assertEqual(validate_recipe(b"FROM sbx/java:latest\n"), ("java", ()))
        self.assertEqual(validate_recipe(
            b"FROM ubuntu:24.04\nRUN useradd --create-home --shell /bin/bash sandbox\n"
            b'ENV HOME=/home/sandbox\nUSER sandbox\nCMD ["/bin/bash"]\n'
        ), (None, ()))
        self.assertIsNone(load_definition("ubuntu").parent)
        for name in ("claude", "codex", "pi"):
            with self.subTest(name=name):
                definition = load_definition(name)
                self.assertEqual(definition.parent, "ubuntu")
                self.assertEqual(definition.get_command(), [name])

    def test_only_packaged_agents_can_mount_download_cas_for_a_pinned_download(self):
        for agent, (url, digest) in AGENT_PINS.items():
            with self.subTest(agent=agent):
                recipe = load_definition(agent).recipe
                command = download_command(recipe)
                self.assertIn(url, command)
                self.assertIn(digest, command)
                self.write_recipe(f"{agent}-extension", recipe)
                with self.assertRaises(ValueError):
                    load_definition(f"{agent}-extension")
                second_mount = b"\nRUN --mount=type=secret,id=sbx-download-ca true\n"
                with self.assertRaises(ValueError):
                    validate_recipe(recipe + second_mount, can_mount_download_ca=True)

    def test_only_literal_public_or_logical_parent_is_accepted(self):
        for source in ("alpine", "ubuntu:24.04", "ghcr.io/org/tool:1.2",
                       "docker.io/library/ubuntu@sha256:" + "a" * 64):
            with self.subTest(source=source):
                self.assertEqual(validate_recipe(f"FROM {source}\n".encode()), (None, ()))
        for source in (
            "", "$BASE", "${BASE:-ubuntu}", "'ubuntu'", "ubuntu:24.04 AS stage", "--platform=linux/arm64 ubuntu",
            "ubuntu # comment", "scratch", "https://example.org/file", "../local", "ubuntu@sha256:abcd",
            "sbx/ubuntu", "sbx/ubuntu:old", "sbx/sbx-private:latest", "sbx/ls:latest", "sbx/a/b:latest",
            "sbx/foo:latest@sha256:" + "a" * 64, "sbx/Bad:latest", "sbx/../foo:latest", "SBX/ubuntu:latest",
            "docker.io/sbx/ubuntu:latest", "index.docker.io/sbx/code:latest", "sbx-stage/build:latest",
            "docker.io/sbx-private/build:latest", "ubuntu:sbx-candidate", "sbx/ubuntu:sbx-123",
            "sha256:" + "a" * 64, "a" * 64, "sbx@sha256:" + "a" * 64,
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                validate_recipe(f"FROM {source}\n".encode())

    def test_single_stage_grammar_rejects_directives_and_ambiguous_instructions(self):
        base = b"FROM ubuntu:24.04\n"
        for prefix in (
            b"# syntax=docker/dockerfile:1\n", b"  #EsCape = `\n", b"# check=skip=all\n",
            b"\xef\xbb\xbf", b"ARG BASE=ubuntu\n", b"RUN true\n", b"# hidden\rFROM other\n",
        ):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                validate_recipe(prefix + base)
        for instruction in (
            b"FROM another", b"  fRoM another", b"FRO\\\nM another", b"ARG BASE",
            b"COPY --from=external /file /dest", b"COPY --fr\\\nom=x /file /dest",
            b"ADD https://example.org/file /dest", b"ONBUILD COPY --from=x /a /b",
            b"RUN --mount=type=bind,from=x true", b"RUN  --mount=type=secret true",
            b"RUN \\\n    --mount=type=ssh true", b"RUN --mo\\\nunt=type=cache true",
            b"RUN <<EOF\ntrue\nEOF", b"RUN true\x00", b"RUN true \\", b"RUN true \\ \nFROM other",
            b"RUN true \\\n    # comment\nFROM other", b"RUN true\x0bFROM other", b"RUN true\xff",
            b"RUN true \\\n    FROM sbx/other:latest", b"RUN true \\\n    COPY --from=x /a /b",
            b"USER $ACTOR", b"CMD $EXEC", b"ENV FOO", b"NOTANINSTRUCTION x",
        ):
            with self.subTest(instruction=instruction), self.assertRaises(ValueError):
                validate_recipe(base + instruction)

    def test_only_explicit_local_copy_files_enter_the_snapshot(self):
        recipe = b"FROM sbx/ubuntu:latest\nCOPY bin/tool.sh /usr/local/bin/tool\nCOPY config /etc/app/\n"
        directory = self.write_recipe("local", recipe).parent
        (directory / "bin").mkdir()
        tool = directory / "bin/tool.sh"
        tool.write_bytes(b"contents")
        (directory / "config").write_bytes(b"\0config")
        (directory / "unrelated").write_bytes(b"excluded")
        parent, sources = validate_recipe(recipe)
        self.assertEqual(parent, "ubuntu")
        self.assertCountEqual(sources, ("bin/tool.sh", "config"))
        definition = load_definition("local")
        tool.unlink()
        self.assertEqual(definition.recipe, recipe)
        self.assertEqual(definition.parent, "ubuntu")
        self.assertEqual(dict(definition.files), {"bin/tool.sh": b"contents", "config": b"\0config"})

    def test_build_identity_separates_global_and_builtin_sources_even_with_identical_bytes(self):
        self.write_recipe("tool", b"FROM ubuntu:24.04\n")
        definition = load_definition("tool")
        global_key = definition.build_identity("tool", None)
        with patch("sbx.settings.BUILTIN_IMAGES", ("tool",)):
            self.assertNotEqual(global_key, definition.build_identity("tool", None))

    def test_no_recipe_does_not_impose_build_permissions_on_project_settings(self):
        directory = self.project / ".sbx"
        directory.mkdir()
        directory.chmod(0o775)
        (directory / "config.yaml").write_text("default_image: ubuntu")
        self.assertIsNone(load_workspace_definition(self.project, self.project.stat()))
        (directory / "Containerfile").write_text("FROM ubuntu:24.04")
        with self.assertRaises(ValueError):
            load_workspace_definition(self.project, self.project.stat())

    def test_workspace_definition_captures_only_private_explicit_inputs(self):
        identity = self.project.stat()
        self.assertIsNone(load_workspace_definition(self.project, identity))
        directory = self.project / ".sbx"
        directory.mkdir()
        self.assertIsNone(load_workspace_definition(self.project, identity))
        recipe = directory / "Containerfile"
        recipe.write_bytes(b"FROM sbx/ubuntu:latest\nCOPY data/file /dest\n")
        source = directory / "data/file"
        source.parent.mkdir()
        source.write_bytes(b"captured")
        (directory / "config.yaml").write_bytes(b"not an input")
        with self.assertRaises((OSError, ValueError)):
            load_workspace_definition(self.project, self.home.stat())
        definition = load_workspace_definition(self.project, identity)
        self.assertEqual(definition.recipe, recipe.read_bytes())
        self.assertEqual(definition.parent, "ubuntu")
        source.write_bytes(b"changed")
        self.assertEqual(definition.files, (("data/file", b"captured"),))
        for path in (source, source.parent, recipe, directory):
            with self.subTest(path=path):
                mode = path.stat().st_mode
                path.chmod(mode | 0o020)
                with self.assertRaises((OSError, ValueError)):
                    load_workspace_definition(self.project, identity)
                path.chmod(mode)
                target = path.rename(self.home / path.name)
                path.symlink_to(target)
                with self.assertRaises((OSError, ValueError)):
                    load_workspace_definition(self.project, identity)
                path.unlink()
                target.rename(path)
        source.unlink()
        with self.assertRaises((OSError, ValueError)):
            load_workspace_definition(self.project, identity)
        source.hardlink_to(directory / "config.yaml")
        with self.assertRaises((OSError, ValueError)):
            load_workspace_definition(self.project, identity)

    def test_copy_rejects_ambiguous_or_private_sources(self):
        for arguments in (
            "../outside /dest", "sub/../../foo /dest", "/etc/passwd /dest", "* /dest", "$VAR /dest",
            "a/./b /dest", "a//b /dest", "a b /dest", "--chown=root a /dest", '"a" /dest',
            "a relative", "a /../dest", "a /$DEST", ".ssh/key /dest", "Containerfile /dest",
            "Containerfile.dockerignore /dest", "https://example.org/file /dest",
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                validate_recipe(f"FROM ubuntu\nCOPY {arguments}\n".encode())

    def test_copy_requires_an_exact_regular_unlinked_file_inside_the_definition(self):
        path = self.write_recipe("custom")
        private = self.images.parent / "config.toml"
        private.write_bytes(b"private")
        (path.parent / "root").symlink_to(self.images.parent)
        (path.parent / "link").symlink_to(private)
        (path.parent / "alias").hardlink_to(private)
        (path.parent / "folder").mkdir()
        (path.parent / "Case").touch()
        for name in ("root/config.toml", "link", "alias", "folder", "missing", "case"):
            path.write_text(f"FROM ubuntu\nCOPY {name} /dest\n")
            with self.subTest(name=name), self.assertRaises((ValueError, OSError)):
                load_definition("custom")

    def test_copy_cannot_follow_a_link_swapped_in_at_open(self):
        directory = self.write_recipe("custom", b"FROM ubuntu\nCOPY input /dest\n").parent
        source = directory / "input"
        source.write_bytes(b"allowed")
        private = self.images.parent / "config.toml"
        private.write_bytes(b"private")
        private_info = private.stat()
        allowed = load_definition("custom")
        self.assertEqual(dict(allowed.files), {"input": b"allowed"})
        original_open = os.open
        opened = []

        def swap_at_open(path, *args, **kwargs):
            if os.path.basename(path) == source.name:
                source.unlink()
                source.symlink_to(private)
            fd = original_open(path, *args, **kwargs)
            opened.append(os.fstat(fd))
            return fd

        with patch("os.open", swap_at_open), suppress(OSError, ValueError):
            self.assertEqual(load_definition("custom").files, allowed.files)
        self.assertTrue(source.is_symlink())
        self.assertFalse(any(os.path.samestat(info, private_info) for info in opened), "COPY opened the private target")

    def test_invalid_workspace_recipe_is_visible_but_never_ready(self):
        directory = self.project / ".sbx"
        directory.mkdir()
        (directory / "Containerfile").write_bytes(b"FROM ubuntu\nCOPY missing /dest\n")
        result = self.cli("images", "--format", "json")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx/Containerfile", result.stderr)
        self.assertIn({"image": "workspace", "source": "workspace", "status": "unknown"}, json.loads(result.stdout))
        self.assert_image_query()
        self.assertFalse(self.images.parent.exists())

    def test_inventory_reports_bad_recipe_and_keeps_good_entries(self):
        self.write_recipe("good")
        self.write_recipe("invalid", b"FROM ubuntu\nCOPY --from=external /file /dest\n")
        result = self.cli("images")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid", result.stderr)
        self.assertIn("COPY", result.stderr)
        self.assertNotIn("invalid", result.stdout)
        self.assertRegex(result.stdout, r"(?m)^good +global +not built$")
        self.assert_image_query()

    def test_lookup_and_inventory_reject_links_at_every_level(self):
        recipe = self.write_recipe("linked")
        for path in (recipe, recipe.parent, self.images, self.images.parent, self.home):
            with self.subTest(path=path):
                original = self.project / path.name
                path.rename(original)
                path.symlink_to(original)
                with self.assertRaises((ValueError, OSError)):
                    load_definition("linked")
                result = self.cli("images")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("linked", result.stdout)
            path.unlink()
            original.rename(path)

    def test_symlink_ancestor_of_home_cannot_redirect_selection(self):
        self.write_recipe("redirected")
        alias = self.project / "alias"
        alias.symlink_to(self.home.parent)
        with patch.dict(os.environ, HOME=str(alias / self.home.name)), self.assertRaises((ValueError, OSError)):
            load_definition("redirected")

    def test_relative_home_cannot_turn_the_project_into_a_catalog(self):
        directory = self.project / ".sbx/images/project"
        directory.mkdir(parents=True)
        (directory / "Containerfile").write_text("FROM ubuntu\n")
        for home in (".", ""):
            with self.subTest(home=home):
                self.home = home
                result = self.cli("images")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("project", result.stdout)

    def test_other_accounts_cannot_supply_inputs(self):
        recipe = self.write_recipe("local", b"FROM ubuntu\nCOPY data/file /dest\n")
        folder = recipe.parent / "data"
        folder.mkdir()
        source = folder / "file"
        source.touch()
        for path in (self.images.parent, self.images, recipe.parent, recipe, folder, source):
            # Python 3.14's Path.lstat bypasses the os.stat hook in simulate_owner.
            with (
                self.subTest("foreign owner", path=path), simulate_owner(path, os.getuid() + 1),
                patch("os.lstat", partial(os.stat, follow_symlinks=False)), self.assertRaises((ValueError, OSError)),
            ):
                load_definition("local")
            original = path.stat().st_mode
            for write_bit in (0o020, 0o002):
                path.chmod(original | write_bit)
                with self.subTest(path=path, mode=write_bit), self.assertRaises((ValueError, OSError)):
                    load_definition("local")
            path.chmod(original)
        self.assertEqual(load_definition("local").files, (("data/file", b""),))

    def test_missing_and_nonregular_recipes_report_errors_without_blocking(self):
        for name in ("missing", "pipe", "directory"):
            (self.images / name).mkdir(parents=True)
        os.mkfifo(self.images / "pipe/Containerfile")
        (self.images / "directory/Containerfile").mkdir()
        result = self.cli("images")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        for name in ("missing", "pipe", "directory"):
            self.assertIn(name, result.stderr)

    def test_lookup_requires_exact_names_inside_the_catalog(self):
        self.write_recipe("Case")
        self.write_recipe("../other")
        for name in ("case", "Case", "../other", str(self.images.parent / "other")):
            with self.subTest(name=name), self.assertRaises((ValueError, OSError)):
                load_definition(name)

    def test_inventory_rejects_reserved_or_invalid_names_without_hiding_others(self):
        invalid = ("ubuntu", "codex", "claude", "pi", "images", "profiles", "build", "ls", "ps", "shell",
                   "cache", "workspace", "workspace-" + "a" * 48,
                   "stop", "rm", "sbx-staging", "Upper", "nodot.", "-a", "a-", "a" * 64, "α")
        valid = ("0", "code--2", "b" * 63)
        for name in (*invalid, *valid):
            self.write_recipe(name)
        result = self.cli("images")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertRegex(result.stdout, r"(?m)^ubuntu +builtin +not built$")
        for name in invalid:
            self.assertIn(repr(name), result.stderr)
        rows = [line.split(maxsplit=2) for line in result.stdout.splitlines()]
        self.assertEqual([name for name, source, _ in rows if source == "global"], sorted(valid))

    def test_inventory_includes_user_definitions_despite_broken_defaults(self):
        self.write_recipe("codex-java")
        (self.images.parent / "config.toml").write_text("[invalid")
        result = self.cli("images")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"(?m)^codex-java +global +not built$")
        self.assert_image_query()
