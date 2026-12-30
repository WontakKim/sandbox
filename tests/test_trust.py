from contextlib import redirect_stderr
from copy import deepcopy
import fcntl
import io
import json
import os
from pathlib import Path
import stat
from subprocess import DEVNULL, run
from unittest.mock import patch

from sbx.image import trust
from sbx.image.definitions import Definition, _iter_instructions, load_workspace_definition, workspace_image_name
from sbx.image.generations import current_image
from sbx.image.selection import build_selected_image, resolve_generation
from sbx.host_cas import capture_host_cas
from sbx.progress import Progress
from sbx.state import state_lock
from fixtures import CA, OTHER_CA
from image_fixture import image
from test_build import BuildCase, RECIPES, UBUNTU, USER_RECIPE


class TrustCase(BuildCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))
        (self.home / ".sbx").mkdir()
        self.host_cas = CA
        self.contexts = []
        self.variant_parent = None
        self.on_build = self.set_variant_metadata

    def set_variant_metadata(self, stage):
        if self.contexts[-1][1]:
            # Expected parent metadata is independent of the submitted Containerfile.
            parent = self.variant_parent or self.tags[-1][0]
            config = deepcopy(self.images[parent]["variants"][0]["config"])
            config["rootfs"]["diff_ids"].append("sha256:" + "f" * 64)
            self.images[stage]["variants"][0]["config"] = config

    def lookup(self, roots, name="ubuntu"):
        container = Path("/fake/container")
        with state_lock("images") as state:
            base = current_image(container, state, name)
            return trust.current_variant(container, state, name, base, roots)

    def refresh_variant(self, name="ubuntu"):
        container = Path("/fake/container")
        with state_lock("images") as state, Progress(f"Building {name}") as progress:
            base = current_image(container, state, name)
            return trust.build_variant(container, state, name, base, capture_host_cas(), progress)

    def check_context(self, context):
        with (self.state / "locks" / "images.lock").open() as contender, self.assertRaises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_SH | fcntl.LOCK_NB)
        files = {}
        for file in context.iterdir():
            self.assertEqual(stat.S_IMODE(file.lstat().st_mode), 0o600)
            if file.name != "Containerfile":
                files[file.name] = file.read_bytes()
        self.contexts.append((context, files))


class TrustTests(TrustCase):
    def replace_after_capture(self, command, **options):
        if command[1] == "system":
            self.host_cas = b"replaced"
        return self.container(command, **options)

    def test_workspace_build_returns_the_verified_generation_pair_for_preparation(self):
        workspace = self.home / "project"
        (workspace / ".sbx").mkdir(parents=True)
        (workspace / ".sbx/Containerfile").write_bytes(USER_RECIPE)
        definition = load_workspace_definition(workspace, workspace.stat())
        name = workspace_image_name(workspace, workspace.stat().st_dev, workspace.stat().st_ino)
        container = Path("/fake/container")
        with state_lock("images") as state:
            roots = capture_host_cas()
            pair = build_selected_image(container, state, name, definition, roots)
            base = current_image(container, state, name)
            selected = trust.current_variant(container, state, name, base, roots)
            self.assertEqual(pair, (base, selected))
            self.assertIsNotNone(selected)
            self.assertEqual(resolve_generation(container, state, name, roots, definition), pair)
            self.assertEqual(resolve_generation(container, state, name, None, definition), (base, base))
            self.assertEqual(len(self.builds), 2)
            self.assertEqual(list(self.contexts[1][1].values()), [CA])
            self.assertFalse(self.contexts[0][1])

    def test_derived_build_uses_only_captured_bytes_and_retained_ordinary_parent(self):
        self.host_cas = OTHER_CA + CA
        with patch("subprocess.run", side_effect=self.replace_after_capture):
            self.assertEqual(self.build("ubuntu"), 0)
        (parent, target), = self.tags
        self.assertEqual(target, UBUNTU)
        (_, ordinary), (context, certificates) = self.contexts
        self.assertFalse(ordinary)
        self.assertFalse(context.exists())
        self.assertCountEqual(certificates.values(), [CA, OTHER_CA])
        stage, data = self.builds[-1]
        self.assertEqual([call[call.index("--tag") + 1] for call in self.builder_calls], [parent, stage])
        self.assertEqual(self.builder_calls[0][1:6], self.builder_calls[1][1:6])
        self.assertFalse(stage.startswith("sbx/ubuntu:"))
        instructions = list(_iter_instructions(data))
        self.assertEqual(instructions[0], f"FROM {parent}")
        self.assertEqual([line for line in instructions if line.startswith("USER ")], ["USER root", "USER sandbox"])
        startup = self.images[parent]["variants"][0]["config"]["config"]
        startup_command = Definition(data, parent, tuple(certificates.items())).get_command()
        self.assertIn(startup_command, (None, startup["Cmd"]))
        paths = [line.removeprefix("ENV ") for line in instructions if line.startswith("ENV PATH=")]
        if paths:
            self.assertIn(paths[-1], startup["Env"])

        anchors = "/usr/local/share/ca-certificates/"
        copies = {}
        for index, line in enumerate(instructions):
            if line.startswith("COPY "):
                _, name, destination = line.split()
                self.assertIn(destination, (anchors, anchors + name))
                copies[name] = index
        self.assertEqual(copies.keys(), certificates.keys())
        start = max(instructions.index("USER root"), *copies.values()) + 1
        steps = instructions[start:instructions.index("USER sandbox")]
        commands = [line.removeprefix("RUN ") for line in steps if line.startswith("RUN ")]
        self.assertTrue(commands, "no active trust installation after COPY")

        # Exercise the submitted shell and glob expansion, not the host's trust store.
        fixtures = self.home / "anchors"
        fixtures.mkdir()
        for name, contents in certificates.items():
            (fixtures / name).write_bytes(contents)
        (self.home / "chmod").symlink_to("/bin/chmod")
        log = self.home / "trust-calls"
        log.touch(mode=0o600)
        for tool, status in [("update-ca-certificates", "UPDATE_STATUS"), ("openssl", "VERIFY_STATUS")]:
            executable = self.home / tool
            executable.write_text(f'#!/bin/sh\nprintf "%s\\n" {tool} "$@" >> "$CALL_LOG"\nexit "${status}"\n')
            executable.chmod(0o700)

        for update, verify in [(0, 0), (1, 0), (0, 1)]:
            with self.subTest(update=update, verify=verify):
                log.write_text("")
                env = {"PATH": str(self.home), "CALL_LOG": str(log),
                       "UPDATE_STATUS": str(update), "VERIFY_STATUS": str(verify)}
                for command in commands:
                    shell = command.replace(anchors, "anchors/")
                    shell = shell.replace("/usr/sbin/update-ca-certificates", "update-ca-certificates")
                    result = run(["/bin/sh", "-c", shell], env=env, cwd=self.home, stdin=DEVNULL,
                                 capture_output=True, text=True, timeout=5)
                    if result.returncode:
                        break
                self.assertEqual(result.returncode == 0, update == verify == 0, result.stderr)
                arguments = log.read_text().splitlines()
                self.assertIn("update-ca-certificates", arguments)
                if update:
                    self.assertNotIn("openssl", arguments)
                    continue
                self.assertIn("openssl", arguments)
                self.assertLess(arguments.index("update-ca-certificates"), arguments.index("openssl"))
                arguments = arguments[arguments.index("openssl") + 1:]
                self.assertEqual(arguments[0], "verify")
                self.assertIn("-trusted", arguments)
                self.assertEqual(arguments[arguments.index("-trusted") + 1], "/etc/ssl/certs/ca-certificates.crt")
                for name in certificates:
                    self.assertIn(f"anchors/{name}", arguments)

    def test_lookup_requires_the_exact_base_and_trust_snapshot_without_building(self):
        roots = capture_host_cas()
        self.assertEqual(self.build("ubuntu"), 0)
        stage, _ = self.builds[-1]
        generation = self.lookup(roots)
        self.assertEqual(generation["stage"], stage)
        self.assertEqual(generation["identity"]["manifest"], self.images[stage]["variants"][0]["digest"])
        for field, value in [("PLATFORM", "linux/amd64"), ("RECIPE_VERSION", "future")]:
            with patch.object(trust, field, value):
                self.assertIsNone(self.lookup(roots))
        for record in self.state.rglob("*.json"):
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            self.assertNotIn(b"CERTIFICATE", record.read_bytes())
        for changed in (OTHER_CA, OTHER_CA + CA):
            self.host_cas = changed
            self.assertIsNone(self.lookup(capture_host_cas()))
        self.assertEqual(self.lookup(roots), generation)
        self.assertEqual(self.build("ubuntu", "--no-config"), 0)
        self.assertIsNone(self.lookup(roots))
        self.assertEqual(len(self.builds), 3)
        self.assertIn(stage, self.images)

    def test_replaced_or_missing_generation_cannot_be_selected_or_republished(self):
        roots = capture_host_cas()
        self.build("ubuntu")
        stage, _ = self.builds[-1]
        self.images[stage]["variants"][0]["digest"] = "sha256:" + "c" * 64
        with self.assertRaises(SystemExit):
            self.lookup(roots)
        del self.images[stage]
        with self.assertRaises(SystemExit):
            self.lookup(roots)
        with self.assertRaises(SystemExit):
            self.refresh_variant()
        self.assertEqual(len(self.builds), 2)

    def test_one_trust_mapping_cannot_authorize_another(self):
        self.build("ubuntu")
        original, _ = self.builds[-1]
        record, = [file for file in self.state.rglob("*.json") if original in file.read_text()]
        roots = capture_host_cas()
        self.host_cas = OTHER_CA
        self.refresh_variant()
        changed = self.lookup(capture_host_cas())
        self.assertEqual(self.lookup(roots)["stage"], original)
        record.write_text(json.dumps(changed))
        with self.assertRaises(SystemExit):
            self.lookup(roots)

    def test_explicit_refresh_rebuilds_the_agent_using_captured_download_roots(self):
        for _ in range(2):
            self.host_cas = OTHER_CA + CA
            self.expected_downloads["sbx/codex"] = self.host_cas
            with patch("subprocess.run", side_effect=self.replace_after_capture):
                self.assertEqual(self.build("codex"), 0)
            self.assertEqual(self.expected_downloads, {})
            self.assertCountEqual(self.contexts[-1][1].values(), [OTHER_CA, CA])
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/codex:latest", "sbx/codex:latest"])
        self.assertEqual([bool(files) for _, files in self.contexts], [False, False, True, False, True])
        _, (first, _), (variant, recipe), (second, _), (other, updated) = self.builds
        self.assertNotEqual(first, second)
        self.assertNotEqual(variant, other)
        self.assertEqual(recipe.splitlines()[0], f"FROM {first}".encode())
        self.assertEqual(updated.splitlines()[0], f"FROM {second}".encode())

    def test_pi_download_uses_host_roots_unless_configuration_is_disabled(self):
        self.expected_downloads["sbx/pi"] = CA
        self.assertEqual(self.build("pi"), 0)
        self.assertFalse(self.expected_downloads)
        self.assertEqual(self.build("pi", "--no-config"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/pi:latest", "sbx/pi:latest"])
        self.assertEqual([list(files.values()) for _, files in self.contexts], [[], [], [CA], []])

    def test_only_missing_agent_parent_gets_download_secret_not_ubuntu_or_user_recipe(self):
        self.expected_downloads["sbx/claude"] = CA
        recipes = {name: (RECIPES / name / "Containerfile").read_bytes() for name in ("ubuntu", "claude")}
        recipes["extension"] = b"FROM sbx/claude:latest\nRUN true\n"
        self.write_recipe("extension", recipes["extension"])

        def inherit(stage):
            name = stage.removeprefix("sbx/").split(":")[0]
            if name not in recipes:
                self.set_variant_metadata(stage)
                return
            expected = recipes[name]
            for parent, alias in self.tags:
                expected = expected.replace(alias.encode(), parent.encode())
            self.assertEqual(self.builds[-1][1], expected)
            if name == "extension":
                self.tag("sbx/claude:latest", stage)

        self.on_build = inherit
        self.assertEqual(self.build("extension"), 0)
        self.assertFalse(self.expected_downloads)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/claude:latest", "sbx/extension:latest"])
        self.assertEqual([list(files.values()) for _, files in self.contexts], [[], [], [], [CA]])

    def test_user_variant_requires_the_original_command_arguments_and_search_path(self):
        self.write_recipe("dev", USER_RECIPE.replace(b'"/bin/bash"]', b'"/bin/bash", "--noprofile"]'))
        command = ["/bin/bash", "--noprofile"]
        roots = capture_host_cas()
        changes = {"Env": ["HOME=/home/sandbox", "PATH=/opt/tools:/usr/bin", "LANG=C"]}

        def configure(stage):
            self.set_variant_metadata(stage)
            startup = self.images[stage]["variants"][0]["config"]["config"]
            if self.contexts[-1][1]:
                startup.update(changes)
            else:
                startup.update(Cmd=command, Env=["HOME=/home/sandbox", "PATH=/opt/tools:/usr/bin"])

        self.on_build = configure
        self.assertEqual(self.build("dev"), 0)
        original = self.lookup(roots, "dev")
        self.assertEqual(original["identity"]["command"], command)
        for changes in [{"Env": ["HOME=/home/sandbox", "PATH=/opt/bin"]}, {"Cmd": ["/bin/bash"]}]:
            with self.subTest(changes=changes):
                with self.assertRaises(SystemExit):
                    self.refresh_variant("dev")
                self.assertEqual(self.lookup(roots, "dev"), original)
        self.assertEqual([target for _, target in self.tags], ["sbx/dev:latest"])

    def test_output_must_extend_parent_and_preserve_sandbox_startup(self):
        self.build("ubuntu", "--no-config")
        roots = capture_host_cas()

        def corrupt(stage):
            self.set_variant_metadata(stage)
            config = self.images[stage]["variants"][0]["config"]
            if change == "no extra layer":
                config["rootfs"]["diff_ids"].pop()
            elif change == "different parent":
                config["rootfs"]["diff_ids"][0] = "sha256:" + "d" * 64
            else:
                config["config"].update(change)

        self.on_build = corrupt
        for change in ["no extra layer", "different parent", {"User": "root"}, {"Cmd": ["other"]},
                       {"Env": ["HOME=/root", "PATH=/usr/bin"]}, {"Env": ["HOME=/home/sandbox", "PATH=/other"]}]:
            with self.subTest(change=change):
                with self.assertRaises(SystemExit):
                    self.refresh_variant()
                self.assertIsNone(self.lookup(roots))

    def test_failed_refresh_preserves_previous_mapping_and_generations(self):
        self.build("ubuntu")
        roots = capture_host_cas()
        original = self.lookup(roots)
        for status, expected in [(127, 127), (-9, 137)]:
            self.build_status = status
            with self.assertRaises(SystemExit) as failure:
                self.refresh_variant()
            self.assertEqual(failure.exception.code, expected)
            self.assertEqual(self.lookup(roots), original)
        self.build_status = 0
        with patch("os.replace", side_effect=OSError("failed publication")):
            with self.assertRaisesRegex(OSError, "failed publication"):
                self.refresh_variant()
        self.assertEqual(self.lookup(roots), original)
        self.refresh_variant()
        self.assertEqual(self.lookup(roots)["stage"], self.builds[-1][0])
        self.assertIn(original["stage"], self.images)
        self.assertNotEqual(self.builds[-1][0], original["stage"])

    def test_changed_ordinary_parent_blocks_publication(self):
        self.build("ubuntu", "--no-config")
        parent, _ = self.builds[0]
        original = self.images[parent]

        def replace(stage):
            self.set_variant_metadata(stage)
            self.images[parent] = image(parent, 99)

        self.on_build = replace
        with self.assertRaisesRegex(SystemExit, "ubuntu"):
            self.refresh_variant()
        self.images[parent] = original
        self.assertIsNone(self.lookup(capture_host_cas()))

    def test_foreign_base_or_stage_is_not_used_or_overwritten(self):
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        del self.images[UBUNTU]
        self.assertEqual(self.build("ubuntu", "--no-config"), 0)
        self.reserved_stages = True
        with self.assertRaisesRegex(SystemExit, "already exists"):
            self.refresh_variant()
        self.assertEqual(len(self.builds), 1)

    def test_capture_errors_stop_build_before_runtime_setup(self):
        self.host_cas = b"private-marker"
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.assertIn("host CA", errors.getvalue())
        self.assertNotIn("private-marker", errors.getvalue())
        with patch("shutil.which", return_value=None), redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit):
                self.build("codex")
            self.assertIn("sbx-builder", errors.getvalue())
        self.assertEqual(self.calls, [])
