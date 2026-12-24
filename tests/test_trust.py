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
from sbx.image.definitions import Definition, _iter_instructions
from sbx.image.generations import current_image
from sbx.profiles import capture_profile
from sbx.state import state_lock
from test_build import BuildCase, image, RECIPES, UBUNTU, USER_RECIPE
from test_profiles import CA


class TrustCase(BuildCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(os.umask, os.umask(0o022))
        self.certs = self.home / ".sandbox/profiles/company/certs"
        self.certs.mkdir(parents=True)
        self.anchor = self.certs / "root.crt"
        self.anchor.write_bytes(CA)
        self.contexts = []
        self.on_build = self.set_variant_metadata

    def set_variant_metadata(self, stage):
        if self.contexts[-1][1]:
            # Supply inspection metadata independently of the submitted Containerfile.
            parent, _ = self.tags[-1]
            config = deepcopy(self.images[parent]["variants"][0]["config"])
            config["rootfs"]["diff_ids"].append("sha256:" + "f" * 64)
            self.images[stage]["variants"][0]["config"] = config

    def lookup(self, profile, name="ubuntu"):
        container = Path("/fake/container")
        with state_lock("images") as state:
            base = current_image(container, state, name)
            return trust.current_variant(container, state, name, base, profile)

    def check_context(self, context):
        with (self.state / "images.lock").open() as contender, self.assertRaises(BlockingIOError):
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
            self.anchor.write_bytes(b"replaced")
        return self.container(command, **options)

    def test_derived_build_uses_only_captured_bytes_and_retained_ordinary_parent(self):
        self.assertEqual(self.build("ubuntu"), 0)
        (parent, _), = self.tags
        second = CA.replace(b"\n", b"\r\n")
        (self.certs / "other.crt").write_bytes(second)

        with patch("subprocess.run", side_effect=self.replace_after_capture):
            self.assertEqual(self.build("ubuntu", "-p", "company"), 0)
        self.assertEqual(self.tags, [(parent, UBUNTU)])
        (_, ordinary), (context, certificates) = self.contexts
        self.assertFalse(ordinary)
        self.assertFalse(context.exists())
        self.assertCountEqual(certificates.values(), [CA, second])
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
        company = capture_profile("company")
        self.assertEqual(self.build("ubuntu", "-p", "company"), 0)
        stage, _ = self.builds[-1]
        generation = self.lookup(company)
        self.assertEqual(generation["stage"], stage)
        self.assertEqual(generation["identity"]["manifest"], self.images[stage]["variants"][0]["digest"])
        for field, value in [("PLATFORM", "linux/amd64"), ("RECIPE_VERSION", "future")]:
            with patch.object(trust, field, value):
                self.assertIsNone(self.lookup(company))
        for record in self.state.glob("*.json"):
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            self.assertNotIn(b"CERTIFICATE", record.read_bytes())
        self.anchor.write_bytes(CA.rstrip())
        self.assertIsNone(self.lookup(capture_profile("company")))
        self.anchor.write_bytes(CA)
        self.anchor.rename(self.certs / "renamed.crt")
        self.assertIsNone(self.lookup(capture_profile("company")))
        (self.certs / "renamed.crt").rename(self.anchor)
        self.certs.parent.rename(self.certs.parent.with_name("other"))
        self.assertIsNone(self.lookup(capture_profile("other")))
        self.assertEqual(self.lookup(company), generation)
        self.assertEqual(self.build("ubuntu", "--no-profile"), 0)
        self.assertIsNone(self.lookup(company))
        self.assertEqual(len(self.builds), 3)
        self.assertIn(stage, self.images)

    def test_replaced_or_missing_generation_cannot_be_selected_or_republished(self):
        company = capture_profile("company")
        self.build("ubuntu", "-p", "company")
        stage, _ = self.builds[-1]
        self.images[stage]["variants"][0]["digest"] = "sha256:" + "c" * 64
        with self.assertRaises(SystemExit):
            self.lookup(company)
        del self.images[stage]
        with self.assertRaises(SystemExit):
            self.lookup(company)
        with self.assertRaises(SystemExit):
            self.build("ubuntu", "-p", "company")
        self.assertEqual(len(self.builds), 2)

    def test_one_profile_mapping_cannot_authorize_another(self):
        self.build("ubuntu", "-p", "company")
        original, _ = self.builds[-1]
        record, = [file for file in self.state.glob("*.json") if original in file.read_text()]
        company = capture_profile("company")
        self.anchor.write_bytes(CA.rstrip())
        self.build("ubuntu", "-p", "company")
        changed = self.lookup(capture_profile("company"))
        self.assertEqual(self.lookup(company)["stage"], original)
        record.write_text(json.dumps(changed))
        with self.assertRaises(SystemExit):
            self.lookup(company)

    def test_missing_agent_prepares_only_ordinary_parents(self):
        first = CA.rstrip().replace(b"\n", b"\r\n")
        (self.certs / "first.crt").write_bytes(first)
        self.expected_downloads["sbx/codex"] = first + b"\n" + CA

        with patch("subprocess.run", side_effect=self.replace_after_capture):
            self.assertEqual(self.build("--profile", "company", "codex"), 0)
        self.assertCountEqual(self.contexts[-1][1].values(), [first, CA])
        self.anchor.write_bytes(CA)
        self.assertEqual(self.build("-p", "company", "codex"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/codex:latest"])
        self.assertEqual([bool(files) for _, files in self.contexts], [False, False, True, True])
        (_, _), (codex, _), (first, _), (second, _) = self.builds
        self.assertNotEqual(first, second)
        for _, recipe in self.builds[2:]:
            self.assertEqual(recipe.splitlines()[0], f"FROM {codex}".encode())

    def test_user_extension_and_its_missing_agent_parent_receive_no_download_cas(self):
        recipes = {name: (RECIPES / name / "Containerfile").read_bytes() for name in ("ubuntu", "claude")}
        recipes["extension"] = b"FROM sbx/claude:latest\nRUN true\n"
        self.write_recipe("extension", recipes["extension"])

        def inherit(stage):
            name = stage.removeprefix("sbx/").split(":")[0]
            if name not in recipes:
                self.set_variant_metadata(stage)
                return
            self.assertEqual(self.builds[-1][1], recipes[name])
            if name == "extension":
                self.tag("sbx/claude:latest", stage)

        self.on_build = inherit
        self.assertEqual(self.build("extension", "-p", "company"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/claude:latest", "sbx/extension:latest"])
        self.assertEqual([list(files.values()) for _, files in self.contexts], [[], [], [], [CA]])

    def test_user_variant_requires_the_original_command_arguments_and_search_path(self):
        self.write_recipe("dev", USER_RECIPE.replace(b'"/bin/bash"]', b'"/bin/bash", "--noprofile"]'))
        command = ["/bin/bash", "--noprofile"]
        profile = capture_profile("company")
        changes = {"Env": ["HOME=/home/sandbox", "PATH=/opt/tools:/usr/bin", "LANG=C"]}

        def configure(stage):
            self.set_variant_metadata(stage)
            startup = self.images[stage]["variants"][0]["config"]["config"]
            if self.contexts[-1][1]:
                startup.update(changes)
            else:
                startup.update(Cmd=command, Env=["HOME=/home/sandbox", "PATH=/opt/tools:/usr/bin"])

        self.on_build = configure
        self.assertEqual(self.build("dev", "-p", "company"), 0)
        original = self.lookup(profile, "dev")
        self.assertEqual(original["identity"]["command"], command)
        for changes in [{"Env": ["HOME=/home/sandbox", "PATH=/opt/bin"]}, {"Cmd": ["/bin/bash"]}]:
            with self.subTest(changes=changes):
                with self.assertRaises(SystemExit):
                    self.build("dev", "-p", "company")
                self.assertEqual(self.lookup(profile, "dev"), original)
        self.assertEqual([target for _, target in self.tags], ["sbx/dev:latest"])

    def test_output_must_extend_parent_and_preserve_sandbox_startup(self):
        self.build("ubuntu")
        profile = capture_profile("company")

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
                    self.build("ubuntu", "-p", "company")
                self.assertIsNone(self.lookup(profile))

    def test_failed_refresh_preserves_previous_mapping_and_generations(self):
        self.build("ubuntu", "-p", "company")
        company = capture_profile("company")
        original = self.lookup(company)
        for status, expected in [(127, 127), (-9, 137)]:
            self.build_status = status
            with self.assertRaises(SystemExit) as failure:
                self.build("ubuntu", "-p", "company")
            self.assertEqual(failure.exception.code, expected)
            self.assertEqual(self.lookup(company), original)
        self.build_status = 0
        with patch("os.replace", side_effect=OSError("failed publication")):
            with self.assertRaisesRegex(SystemExit, "failed publication"):
                self.build("ubuntu", "-p", "company")
        self.assertEqual(self.lookup(company), original)
        self.assertEqual(self.build("ubuntu", "-p", "company"), 0)
        self.assertEqual(self.lookup(company)["stage"], self.builds[-1][0])
        self.assertIn(original["stage"], self.images)
        self.assertNotEqual(self.builds[-1][0], original["stage"])

    def test_changed_ordinary_parent_blocks_publication(self):
        self.build("ubuntu")
        parent, _ = self.builds[0]
        original = self.images[parent]

        def replace(stage):
            self.set_variant_metadata(stage)
            self.images[parent] = image(parent, 99)

        self.on_build = replace
        with self.assertRaisesRegex(SystemExit, "ubuntu"):
            self.build("ubuntu", "-p", "company")
        self.images[parent] = original
        self.assertIsNone(self.lookup(capture_profile("company")))

    def test_foreign_base_or_stage_is_not_used_or_overwritten(self):
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu", "-p", "company")
        self.assertEqual(self.builds, [])
        del self.images[UBUNTU]
        self.assertEqual(self.build("ubuntu"), 0)
        self.reserved_stages = True
        with self.assertRaisesRegex(SystemExit, "already exists"):
            self.build("ubuntu", "-p", "company")
        self.assertEqual(len(self.builds), 1)

    def test_profile_errors_are_reported_before_runtime_setup(self):
        self.anchor.write_bytes(b"bad certificate")
        for options, reason in [
            (("-p", "company"), "root.crt"),
            (("--profile", ""), "profile"),
            (("--no-profile", "-p", "company"), "not allowed"),
        ]:
            with self.subTest(options=options), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit):
                    self.build("ubuntu", *options)
                self.assertIn(reason, errors.getvalue())
                self.assertNotIn("bad certificate", errors.getvalue())
        self.assertEqual(self.calls, [])
