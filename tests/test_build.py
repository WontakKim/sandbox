from contextlib import ExitStack, chdir, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
from subprocess import Popen, run
import tempfile
import unittest
from unittest.mock import patch

import sbx
from sbx.image.definitions import load_workspace_definition, workspace_image_name
from sbx.image.generations import current_image, image_identity
from sbx.image.selection import resolve_generation
from sbx.state import state_lock
from image_fixture import image
from integration_network import read_ubuntu_record


UBUNTU = "sbx/ubuntu:latest"
USER_RECIPE = (
    b"FROM ubuntu:24.04\nRUN useradd --create-home --shell /bin/bash sandbox\n"
    b'ENV HOME=/home/sandbox\nUSER sandbox\nCMD ["/bin/bash"]\n'
)
RECIPES = Path(sbx.__file__).parent / "image/builtin"


class BuildCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.home / ".sbx/state"
        (self.home / "kernels").mkdir()
        (self.home / "kernels/default.kernel-arm64").touch()
        self.enterContext(patch.dict(
            os.environ, HOME=str(self.home), SSH_AUTH_SOCK="test-socket", API_TOKEN="test-token",
        ))
        # A builder inheriting fd 0 must see a marker, never the test runner's input or EOF.
        saved_stdin = os.dup(0)
        self.addCleanup(os.close, saved_stdin)
        self.addCleanup(os.dup2, saved_stdin, 0)
        with tempfile.TemporaryFile() as host_stdin:
            host_stdin.write(b"test-stdin")
            host_stdin.seek(0)
            os.dup2(host_stdin.fileno(), 0)
        self.enterContext(patch("shutil.which", side_effect=lambda name: f"/fake/{name}"))
        self.enterContext(patch("signal.signal"))
        self.enterContext(patch("subprocess.run", side_effect=self.container))
        self.prepare_cache = self.enterContext(patch("sbx.cache.prepare_bundle", autospec=True))
        self.host_cas = b""
        self.exports = 0
        self.calls = []
        self.builder_calls = []
        self.builds = []
        self.expected_files = {}
        self.expected_downloads = {}
        self.build_status = 0
        self.tags = []
        self.images = {}
        self.reserved_stages = False
        self.inspect_result = None
        self.on_build = lambda stage: None
        self.on_tag = lambda source, target: None

    def container(self, command, **options):
        executable, *args = command
        if args == ["host-cas"]:
            self.assertEqual(str(executable), "/fake/sbx-builder")
            self.exports += 1
            return subprocess.CompletedProcess(command, 0, self.host_cas, b"")
        self.assertEqual(str(executable), "/fake/sbx-builder" if args[0] == "build" else "/fake/container")
        self.calls.append(args)
        if args == ["system", "status", "--format", "json"]:
            result = {"status": "running", "paths": {"appRoot": str(self.home)}}
            return subprocess.CompletedProcess(command, 0, json.dumps(result).encode())
        if args == ["image", "list", "--format", "json"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(list(self.images.values())).encode())
        if args[:2] == ["image", "inspect"]:
            ref = args[2]
            if ref == UBUNTU and self.inspect_result is not None:
                return subprocess.CompletedProcess(command, *self.inspect_result)
            if self.reserved_stages and not ref.endswith(":latest"):
                self.images[ref] = image(ref)
            if ref not in self.images:
                return subprocess.CompletedProcess(command, 1, b"", f"Error: image not found: {ref}\n".encode())
            return subprocess.CompletedProcess(command, 0, json.dumps([self.images[ref]]).encode())
        if args[0] == "build":
            self.assertEqual(args[6], "--tag")
            self.assertEqual(len(args), 9)
            bundle = self.expected_downloads.pop(args[7].split(":")[0], b"")
            stdin, data = options.get("stdin"), options.get("input")
            # Observe the builder's input even when launch tests replace Popen for the gateway.
            with patch("subprocess.Popen", Popen):
                received = run(["/bin/cat"], stdin=stdin, input=data, capture_output=True, check=True, timeout=5)
            self.assertTrue(received.stdout == bundle, "incorrect download CA input")
            self.assertIsNotNone(options.get("env"), "builder inherits host environment")
            arguments_and_environment = repr((command, options["env"]))
            for marker in ("CERTIFICATE", "SSH_AUTH_SOCK", "API_TOKEN", "test-socket", "test-token", "test-stdin"):
                self.assertFalse(marker in arguments_and_environment, "secret in arguments or environment")
            self.builder_calls.append(list(map(str, args)))
            context = Path(args[-1]).resolve()
            recipe = context / "Containerfile"
            self.check_context(context)
            self.assertEqual(stat.S_IMODE(context.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(recipe.stat().st_mode), 0o600)
            stage = args[args.index("--tag") + 1]
            self.builds.append((stage, recipe.read_bytes()))
            if self.build_status:
                return subprocess.CompletedProcess(command, self.build_status)
            self.images[stage] = image(stage, len(self.builds))
            for agent in ("claude", "codex", "pi"):
                if stage.startswith(f"sbx/{agent}:"):
                    parent = self.images[UBUNTU]["variants"][0]["config"]
                    child = self.images[stage]["variants"][0]["config"]
                    child["rootfs"]["diff_ids"] = parent["rootfs"]["diff_ids"] + ["sha256:" + "e" * 64]
                    child["config"]["Cmd"] = [agent]
            self.on_build(stage)
        elif args[:2] == ["image", "tag"]:
            source, target = args[2:]
            self.tags.append((source, target))
            status = self.on_tag(source, target)
            if status:
                return subprocess.CompletedProcess(command, status)
            self.tag(source, target)
        else:
            self.fail(args)
        return subprocess.CompletedProcess(command, 0)

    def check_context(self, context):
        staged = context / "Containerfile"
        if self.expected_files:
            files = {str(path.relative_to(context)): path.read_bytes() for path in context.rglob("*")
                     if path != staged and not path.is_dir()}
            self.assertEqual(files, self.expected_files)
        else:
            self.assertEqual(list(context.iterdir()), [staged])

    def tag(self, source, target):
        row = json.loads(json.dumps(self.images[source]))
        row["configuration"]["name"] = "docker.io/" + target
        self.images[target] = row

    def build(self, *args):
        with patch("sys.argv", ["sbx", "build", *args]):
            return sbx.main()

    def write_recipe(self, name, data=USER_RECIPE):
        self.addCleanup(os.umask, os.umask(0o077))
        path = self.home / ".sbx/images" / name / "Containerfile"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class BuildTests(BuildCase):
    def test_build_prepares_the_published_pins_under_the_image_lock(self):
        def check(container, state, name, base, selected, host_cas, *, workspace=None):
            with self.assertRaises(SystemExit), state_lock("images", wait=False):
                self.fail("image lock released before preparation")
            self.assertEqual(current_image(container, state, name), base)
            self.assertEqual(selected, base)
            self.assertIsNone(host_cas)

        self.prepare_cache.side_effect = check
        self.write_recipe("dev")
        workspace = self.home / "project"
        (workspace / ".sbx").mkdir(parents=True)
        (workspace / ".sbx/Containerfile").write_bytes(USER_RECIPE)
        for image in ("ubuntu", "dev", None):
            with self.subTest(image=image):
                self.prepare_cache.reset_mock()
                args = ["-w", str(workspace)] if image is None else [image]
                self.assertEqual(self.build(*args, "--no-config"), 0)
                self.prepare_cache.assert_called_once()
                self.assertEqual(self.prepare_cache.call_args.kwargs.get("workspace"), workspace if image is None else None)

    def test_preparation_failure_preserves_successful_image_for_automatic_retry(self):
        self.prepare_cache.side_effect = SystemExit("sbx: cannot confirm disk detachment")
        with self.assertRaisesRegex(SystemExit, "build succeeded.*cache preparation failed.*detachment"):
            self.build("ubuntu", "--no-config")
        with state_lock("images") as state:
            pair = resolve_generation(Path("/fake/container"), state, "ubuntu", None)
        self.assertEqual(pair, self.prepare_cache.call_args.args[3:5])
        self.assertEqual(len(self.builds), 1)

    def test_workspace_build_uses_captured_inputs_and_isolates_identical_definitions(self):
        workspaces = [self.home / name for name in ("one", "two")]
        recipe = USER_RECIPE + b"COPY data /tmp/data\n"
        self.expected_files = {"data": b"declared"}
        for path in workspaces:
            directory = path / ".sbx"
            directory.mkdir(parents=True)
            (directory / "Containerfile").write_bytes(recipe)
            (directory / "data").write_bytes(b"declared")
            (directory / "unrelated").write_text("excluded")
            (path / "data").write_text("excluded")

        def replace(command, **options):
            if command[1] == "system":
                (workspaces[0] / ".sbx/data").write_text("changed")
            return self.container(command, **options)

        with chdir(workspaces[0]), patch("subprocess.run", side_effect=replace):
            self.assertEqual(self.build(), 0)
            self.assertEqual(self.build("-w", str(workspaces[1])), 0)
        self.assertEqual([data for _, data in self.builds], [recipe, recipe])
        self.assertEqual(len({stage.split(":")[0] for stage, _ in self.builds}), 2)
        self.assertTrue(all(not Path(call[-1]).exists() for call in self.builder_calls))
        self.expected_files = {}
        self.write_recipe("dev")
        self.assertEqual(self.build("dev", "-w", str(workspaces[0])), 0)
        self.assertEqual(self.builds[-1][1], USER_RECIPE)

    def test_workspace_reuse_tracks_copy_contents_and_pinned_global_parent_only(self):
        project = self.home / "project"
        directory = project / ".sbx"
        directory.mkdir(parents=True)
        recipe = directory / "Containerfile"
        recipe.write_text("FROM sbx/base:latest\nCOPY lock /tmp/lock\n")
        source = directory / "lock"
        source.write_bytes(b"one")
        name = workspace_image_name(project, project.stat().st_dev, project.stat().st_ino)

        def resolve():
            definition = load_workspace_definition(project, project.stat())
            with state_lock("images") as state:
                return resolve_generation(Path("/fake/container"), state, name, None, definition)[1]

        def inherit(stage):
            if not stage.startswith("sbx/base:"):
                child = self.images[stage]["variants"][0]["config"]
                parent = self.images["sbx/base:latest"]["variants"][0]["config"]
                child["rootfs"]["diff_ids"] = parent["rootfs"]["diff_ids"] + child["rootfs"]["diff_ids"]

        self.on_build = inherit
        base = self.write_recipe("base")
        with self.assertRaisesRegex(SystemExit, "sbx build base"):
            resolve()
        self.assertFalse(self.builds)
        self.assertEqual(self.build("base"), 0)
        self.expected_files = {"lock": b"one"}
        first = resolve()
        self.assertEqual(self.builds[-1][1].splitlines()[0], f"FROM {self.builds[0][0]}".encode())
        (project / "README").touch()
        (directory / "other").touch()
        source.touch()
        base.write_bytes(USER_RECIPE + b"# not published\n")
        self.assertEqual(resolve(), first)
        self.assertEqual(len(self.builds), 2)
        source.write_bytes(b"two")
        self.expected_files = {"lock": b"two"}
        second = resolve()
        self.assertNotEqual(second, first)
        self.expected_files = {}
        self.assertEqual(self.build("base"), 0)
        self.expected_files = {"lock": b"two"}
        third = resolve()
        self.assertNotEqual(third, second)
        self.assertEqual(self.builds[-1][1].splitlines()[0], f"FROM {self.builds[-2][0]}".encode())
        recipe.write_text(recipe.read_text() + "# changed\n")
        self.build_status = 19
        with self.assertRaises(SystemExit) as failure:
            resolve()
        self.assertEqual(failure.exception.code, 19)
        self.build_status = 0
        self.assertNotEqual(resolve(), third)

    def test_builtin_reuse_tracks_recipe_and_verified_parent_generation(self):
        for name in ("ubuntu", "codex"):
            (self.home / name).mkdir()
            recipe = (RECIPES / name / "Containerfile").read_bytes()
            (self.home / name / "Containerfile").write_bytes(recipe)
        with patch("sbx.image.definitions.PACKAGED", self.home):
            def resolve():
                with state_lock("images") as state:
                    return resolve_generation(Path("/fake/container"), state, "codex", None)[1]

            original = resolve()
            self.assertEqual(resolve(), original)
            self.assertEqual(len(self.builds), 2)
            path = self.home / "codex/Containerfile"
            path.write_bytes(path.read_bytes() + b"\n# changed agent\n")
            selected = resolve()
            self.assertEqual(selected["stage"], self.builds[-1][0])
            self.assertEqual(len(self.builds), 3)
            self.assertEqual(self.build("ubuntu"), 0)
            selected = resolve()
            self.assertEqual(selected["stage"], self.builds[-1][0])
            self.assertEqual(len(self.builds), 5)
            self.assertEqual(self.builds[-1][1].splitlines()[0], f"FROM {self.builds[-2][0]}".encode())
            path = self.home / "ubuntu/Containerfile"
            path.write_bytes(path.read_bytes() + b"\n# changed parent\n")
            selected = resolve()
            self.assertEqual(selected["stage"], self.builds[-1][0])
            self.assertEqual(len(self.builds), 7)

    def test_workspace_build_requires_a_definition_not_a_default(self):
        project = self.home / "project"
        (project / ".sbx").mkdir(parents=True)
        (project / ".sbx/config.yaml").write_text("default_image: ubuntu")
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            self.build("-w", str(project))
        self.assertIn(".sbx/Containerfile", error.getvalue())
        self.assertEqual(self.calls, [])

    def test_builds_use_a_private_builder_with_no_host_secrets(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(len(self.builder_calls), 2)
        first, second = self.builder_calls
        self.assertEqual(first[1:3], ["/fake/container", "/fake/sbx-network"])
        self.assertRegex(first[3], r"^sbx-b-[a-f0-9]{32}$")
        self.assertRegex(first[4], r"^[a-f0-9]{32}$")
        self.assertEqual(first[1:6], second[1:6])
        self.assertNotEqual(self.builds[0][0], self.builds[1][0])

    def test_missing_helpers_cannot_fall_back_or_pin_a_parent(self):
        self.assertEqual(self.build("ubuntu"), 0)
        for missing in ("sbx-builder", "sbx-network"):
            with self.subTest(missing=missing), patch("shutil.which", side_effect=lambda name: (
                None if name == missing else f"/fake/{name}"
            )), self.assertRaisesRegex(SystemExit, missing):
                self.build("codex", "--no-config")
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.build("ubuntu"), 0)

    def test_invalid_builder_record_cannot_select_a_different_container(self):
        self.assertEqual(self.build("ubuntu"), 0)
        path = self.state / "images" / "builder.json"
        owner = json.loads(path.read_bytes())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        for change in ({"id": "buildkit"}, {"token": ""}, {"created": "invalid"}):
            path.write_text(json.dumps(owner | change))
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "builder"):
                self.build("ubuntu")
        self.assertEqual(len(self.builds), 1)

    def test_build_and_refresh_trusted_user_recipe(self):
        path = self.write_recipe("dev")
        self.assertEqual(self.build("dev"), 0)
        updated = USER_RECIPE + b"ENV PROJECT=demo\n"
        path.write_bytes(updated)
        self.assertEqual(self.build("--no-config", "dev"), 0)
        self.assertEqual([recipe for _, recipe in self.builds], [USER_RECIPE, updated])
        self.assertEqual([target for _, target in self.tags], ["sbx/dev:latest"] * 2)

    def test_user_preflight_rejects_bad_recipe_and_missing_input_before_setup(self):
        for data in (b"FROM $BASE", b"FROM ubuntu\nCOPY missing /tool"):
            self.write_recipe("dev", data)
            with self.subTest(data=data), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.build("dev")
        self.assertEqual(self.calls, [])

    def test_user_target_cannot_replace_unowned_image(self):
        self.write_recipe("dev")
        target = "sbx/dev:latest"
        self.images[target] = image(target)
        with self.assertRaisesRegex(SystemExit, target):
            self.build("dev")
        self.assertEqual(self.builds, [])

    def test_user_command_arguments_are_recorded_intact(self):
        recipe = USER_RECIPE.replace(b'"/bin/bash"]', b'"/bin/bash", "--noprofile"]')
        self.write_recipe("dev", recipe)
        command = ["/bin/bash", "--noprofile"]
        self.on_build = lambda stage: self.images[stage]["variants"][0]["config"]["config"].update(Cmd=command)
        self.assertEqual(self.build("dev"), 0)
        with state_lock("images") as state:
            generation = current_image(Path("/fake/container"), state, "dev")
        self.assertEqual(generation["identity"]["command"], command)

    def test_unexpected_command_cannot_replace_an_explicit_user_command(self):
        self.write_recipe("dev", USER_RECIPE + b'CMD ["/bin/bash", "--noprofile"]\n')
        with self.assertRaisesRegex(SystemExit, "command"):
            self.build("dev")
        self.assertEqual(self.tags, [])

    def test_user_startup_refuses_invalid_arguments_or_workspace_executables(self):
        reference = "sbx/dev:latest"
        for command in (None, [], "bash", [""], ["bash", 0], ["bash", "a\x00b"],
                        ["./tool"], ["/"], ["/usr/"], ["/workspace/tool"], ["/usr/../workspace/tool"]):
            row = image(reference)
            row["variants"][0]["config"]["config"]["Cmd"] = command
            with self.subTest(command=command), self.assertRaisesRegex(SystemExit, reference):
                image_identity(row, reference, "dev")

    def test_user_image_needs_sandbox_home_and_an_unambiguous_image_path(self):
        home = "HOME=/home/sandbox"
        self.write_recipe("dev")
        for fields in (
            {"User": "root"}, {"Entrypoint": ["bash"]}, {"Env": ["PATH=/bin"]},
            {"Env": [home]}, {"Env": [home, "PATH="]}, {"Env": [home, "PATH=.:/bin"]},
            {"Env": [home, "PATH=/bin:"]}, {"Env": [home, "PATH=/workspace/bin:/bin"]},
            {"Env": [home, "PATH=/bin", "PATH=/usr/bin"]},
            {"Env": [home, "PATH=/bin\x00x"]}, {"Env": [home, "PATH=/bin", "PATH"]},
        ):
            self.on_build = lambda stage: self.images[stage]["variants"][0]["config"]["config"].update(fields)
            with self.subTest(fields=fields), self.assertRaisesRegex(SystemExit, "sbx/dev:"):
                self.build("dev")
        self.assertEqual(self.tags, [])

    def test_user_context_contains_only_the_preflight_snapshot(self):
        recipe = USER_RECIPE + b"COPY data/a /tmp/a\nCOPY data/b /tmp/b\n"
        path = self.write_recipe("dev", recipe)
        (path.parent / "data").mkdir()
        self.expected_files = {"data/a": b"first", "data/b": b"\0second"}
        for name, data in self.expected_files.items():
            (path.parent / name).write_bytes(data)
        (path.parent / "data/other").touch()
        (path.parent / ".dockerignore").write_text("*")

        def change_inputs(command, **options):
            if command[1] == "system":
                path.write_bytes(b"FROM $CHANGED")
                (path.parent / "data/a").write_bytes(b"changed")
                (path.parent / "data/b").unlink()
            if command[1] == "build":
                for name in self.expected_files:
                    self.assertEqual(stat.S_IMODE((Path(command[-1]) / name).stat().st_mode), 0o644)
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=change_inputs):
            self.assertEqual(self.build("dev"), 0)
        self.assertEqual(self.builds[0][1], recipe)
        context, = [Path(call[-1]) for call in self.calls if call[0] == "build"]
        self.assertFalse(context.exists())

    def test_user_parent_requires_an_explicit_ordinary_build(self):
        self.write_recipe("base")
        self.write_recipe("child", b"FROM sbx/base:latest\n")
        with self.assertRaisesRegex(SystemExit, "sbx build base --no-config"):
            self.build("child")
        self.images["sbx/base:latest"] = image("sbx/base:latest")
        with self.assertRaisesRegex(SystemExit, "unowned"):
            self.build("child")
        self.assertEqual(self.builds, [])

    def test_user_child_consumes_only_the_verified_user_parent(self):
        self.write_recipe("base")
        recipe = b"# FROM sbx/base:latest\n  FROM sbx/base:latest\r\n"
        self.write_recipe("child", recipe)
        parent = "sbx/base:latest"
        self.assertEqual(self.build("base"), 0)

        def inherit_parent(stage):
            pinned = self.tags[0][0]
            self.assertEqual(self.builds[-1][1], f"# FROM sbx/base:latest\n  FROM {pinned}\r\n".encode())
            self.tag(pinned, stage)

        self.on_build = inherit_parent
        self.assertEqual(self.build("child"), 0)
        self.images[parent] = image(parent, 99)
        with self.assertRaisesRegex(SystemExit, parent):
            self.build("child")
        self.assertEqual(len(self.builds), 2)
        self.assertEqual([target for _, target in self.tags], [parent, "sbx/child:latest"])

    def test_user_extension_prepares_missing_packaged_chain_and_inherits_agent_command(self):
        recipe = b"FROM sbx/codex:latest\nENV LANGUAGE=java\n"
        self.write_recipe("java", recipe)

        def inherit_agent(stage):
            if stage.startswith("sbx/java:"):
                pinned = self.tags[1][0]
                self.assertEqual(self.builds[-1][1], f"FROM {pinned}\nENV LANGUAGE=java\n".encode())
                self.tag(pinned, stage)

        self.on_build = inherit_agent
        self.assertEqual(self.build("java"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/codex:latest", "sbx/java:latest"])
        with state_lock("images") as state:
            generation = current_image(Path("/fake/container"), state, "java")
        self.assertEqual(generation["identity"]["command"], ["codex"])

        def wrong_command(stage):
            inherit_agent(stage)
            self.images[stage]["variants"][0]["config"]["config"]["Cmd"] = ["/bin/bash"]

        self.on_build = wrong_command
        with self.assertRaisesRegex(SystemExit, "command"):
            self.build("java")
        self.assertEqual(len(self.tags), 3)

    def test_lost_user_build_pins_its_parent_until_the_exact_output_appears(self):
        parent = "sbx/base:latest"
        self.write_recipe("base")
        self.write_recipe("child", b"FROM sbx/base:latest\n")
        self.assertEqual(self.build("base"), 0)

        def interrupt(stage):
            del self.images[stage]
            raise SystemExit(143)

        self.on_build = interrupt
        with self.assertRaisesRegex(SystemExit, "143"):
            self.build("child")
        self.on_build = lambda stage: None
        stage = self.builds[-1][0]
        self.assertIn(["base", "global", "unknown"], self.inventory())
        with self.assertRaisesRegex(SystemExit, stage):
            self.build("base")
        self.images[stage] = image(stage, 99)
        with self.assertRaisesRegex(SystemExit, "parent layers"):
            self.build("base")
        self.tag(parent, stage)
        self.assertEqual(self.build("base"), 0)
        self.assertEqual([target for _, target in self.tags], [parent, parent])

    def state_snapshot(self):
        return {path: None if path.is_dir() else path.read_bytes() for path in self.state.rglob("*")}

    def inventory(self):
        self.calls.clear()
        before = self.state_snapshot()
        with patch("sys.argv", ["sbx", "images"]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sbx.main(), 0)
        self.assertEqual(self.state_snapshot(), before)
        with self.subTest(query="read-only"):
            self.assertEqual(self.calls, [["image", "list", "--format", "json"]])
        return [line.split(maxsplit=2) for line in output.getvalue().splitlines()]

    def test_images_json_checks_current_workspace_and_global_build_inputs_without_mutation(self):
        def statuses():
            self.calls.clear()
            before = self.state_snapshot()
            with patch("sys.argv", ["sbx", "images", "--format", "json"]), redirect_stdout(io.StringIO()) as output:
                self.assertEqual(sbx.main(), 0)
            self.assertEqual(self.calls, [["image", "list", "--format", "json"]])
            self.assertEqual(self.state_snapshot(), before)
            return {row["image"]: (row["source"], row["status"]) for row in json.loads(output.getvalue())}

        project = self.home / "project"
        directory = project / ".sbx"
        directory.mkdir(parents=True)
        recipe = directory / "Containerfile"
        recipe.write_bytes(USER_RECIPE + b"COPY data /tmp/data\n")
        source = directory / "data"
        source.write_bytes(b"one")
        global_recipe = self.write_recipe("base")
        self.assertEqual(self.build("base"), 0)
        with chdir(project):
            self.assertEqual(statuses()["workspace"], ("workspace", "not built"))
            self.expected_files = {"data": b"one"}
            self.assertEqual(self.build(), 0)
            self.assertEqual(statuses()["workspace"], ("workspace", "ready"))
            self.assertEqual(statuses()["base"], ("global", "ready"))
            source.write_bytes(b"two")
            global_recipe.write_bytes(USER_RECIPE + b"# changed\n")
            self.assertEqual(statuses()["workspace"], ("workspace", "outdated"))
            self.assertEqual(statuses()["base"], ("global", "outdated"))
            self.images[self.builds[-1][0]]["variants"][0]["digest"] = "sha256:" + "f" * 64
            self.assertEqual(statuses()["workspace"], ("workspace", "unknown"))
        self.assertEqual(set(statuses()), {"ubuntu", "claude", "codex", "pi", "base"})

    def test_inventory_distinguishes_a_live_build_from_an_unconfirmed_publication(self):
        self.on_build = lambda stage: self.assertIn(["ubuntu", "builtin", "building"], self.inventory())

        def interrupt(stage, alias):
            self.assertIn(["ubuntu", "builtin", "building"], self.inventory())
            return 19

        self.on_tag = interrupt
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 19)
        self.assertIn(["ubuntu", "builtin", "unknown"], self.inventory())

    def test_inventory_rejects_a_cycle_in_the_builtin_parent_chain(self):
        self.assertEqual(self.build("ubuntu"), 0)
        recipe = self.home / "ubuntu/Containerfile"
        recipe.parent.mkdir()
        recipe.write_text("FROM sbx/ubuntu:latest\n")
        with (patch("sbx.image.definitions.PACKAGED", self.home), patch("sys.argv", ["sbx", "images"]),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(sbx.main(), 1)
        self.assertIn("ubuntu", errors.getvalue())
        self.assertNotIn("ubuntu", output.getvalue())

    def test_inventory_marks_a_builtin_child_outdated_after_its_parent_is_republished(self):
        self.assertEqual(self.build("codex"), 0)
        self.assertIn(["codex", "builtin", "ready"], self.inventory())
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertIn(["codex", "builtin", "outdated"], self.inventory())

    def test_inventory_combines_definitions_and_records_with_actual_latest_tags(self):
        self.write_recipe("dev")
        self.write_recipe("unbuilt")
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.build("dev"), 0)
        (self.home / ".sbx/config.yaml").write_text("[invalid")
        (self.state / "locks" / "images.lock").unlink()
        del self.images[UBUNTU]
        self.assertEqual(self.inventory(), [
            ["IMAGE", "SOURCE", "STATUS"],
            ["ubuntu", "builtin", "unknown"],
            ["claude", "builtin", "not built"],
            ["codex", "builtin", "not built"],
            ["pi", "builtin", "not built"],
            ["dev", "global", "ready"],
            ["unbuilt", "global", "not built"],
        ])
        self.images.clear()
        self.assertIn(["dev", "global", "unknown"], self.inventory())

    def test_inventory_timeout_leaves_recorded_images_unknown(self):
        self.assertEqual(self.build("ubuntu"), 0)

        def timeout(command, **options):
            self.assertGreater(options["timeout"], 0)
            raise subprocess.TimeoutExpired(command, options["timeout"])

        with (patch("subprocess.run", side_effect=timeout), patch("sys.argv", ["sbx", "images"]),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(sbx.main(), 0)
        self.assertIn("timed out", errors.getvalue())
        self.assertRegex(output.getvalue(), r"(?m)^ubuntu +builtin +unknown$")

    def test_inventory_keeps_orphan_records_and_never_promotes_pending_publication(self):
        directory = self.write_recipe("dev").parent
        self.assertEqual(self.build("dev"), 0)
        self.on_tag = lambda source, target: 1
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        directory.rename(self.home / "retired")
        for expected in ("ready", "unknown"):
            with self.subTest(orphan=expected):
                rows = self.inventory()
                self.assertEqual([row for row in rows if row[0] == "dev"], [["dev", "global", expected]])
                self.assertEqual([row for row in rows if row[0] == "ubuntu"], [["ubuntu", "builtin", "unknown"]])
            if expected == "ready":
                del self.images["sbx/dev:latest"]
                self.tag(self.builds[-1][0], UBUNTU)

    def test_network_fixture_accepts_only_a_completed_matching_ubuntu_build_without_mutation(self):
        self.assertEqual(self.build("ubuntu"), 0)
        path = self.state / "images" / "image-ubuntu.json"
        (self.state / "locks" / "images.lock").unlink()
        original = json.loads(path.read_bytes())
        self.calls.clear()
        for change in ("missing inputs", "pending", "changed definition", "unchanged"):
            with self.subTest(change=change), ExitStack() as context:
                record = original.copy()
                if change == "missing inputs":
                    del record["inputs"]
                if change == "pending":
                    record["consumer"] = "sbx/claude:" + "1" * 32
                if change == "changed definition":
                    directory = self.home / "ubuntu"
                    directory.mkdir()
                    data = (RECIPES / "ubuntu/Containerfile").read_bytes()
                    (directory / "Containerfile").write_bytes(data + b"\n# changed\n")
                    context.enter_context(patch("sbx.image.definitions.PACKAGED", self.home))
                path.write_text(json.dumps(record))
                before = self.state_snapshot()
                if change == "unchanged":
                    self.assertEqual(read_ubuntu_record(), original)
                else:
                    with self.assertRaisesRegex(RuntimeError, "ubuntu"):
                        read_ubuntu_record()
                self.assertEqual(self.state_snapshot(), before)
        self.assertEqual(self.calls, [])

    def test_invalid_build_identity_cannot_authorize_a_refresh_or_claim_readiness(self):
        self.assertEqual(self.build("ubuntu"), 0)
        path = self.state / "images" / "image-ubuntu.json"
        record = json.loads(path.read_text())
        record["inputs"] = int("1" * 64)
        path.write_text(json.dumps(record))
        with patch("sys.argv", ["sbx", "images"]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(sbx.main(), 1)
        self.assertRegex(output.getvalue(), r"ubuntu +builtin +unknown")
        with self.assertRaisesRegex(SystemExit, "invalid"):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 1)

    def test_inventory_does_not_report_an_unsafe_or_invalid_record_as_a_build(self):
        self.assertEqual(self.build("ubuntu"), 0)
        record, = self.state.glob("images/image-*.json")
        directory = self.write_recipe("zulu").parent
        self.assertEqual(self.build("zulu"), 0)
        directory.rename(self.home / "retired")
        for change in ("directory", "file", "invalid", "malformed"):
            self.calls.clear()
            self.state.chmod(0o755 if change == "directory" else 0o700)
            record.chmod(0o644 if change == "file" else 0o600)
            if change == "invalid":
                record.write_text('{"current": null}')
            if change == "malformed":
                record.write_text('{')
            with (self.subTest(change=change), patch("sys.argv", ["sbx", "images"]),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(sbx.main(), 1)
                self.assertTrue(errors.getvalue())
                rows = [line.split(maxsplit=2) for line in output.getvalue().splitlines()]
                self.assertEqual([row for row in rows if row[0] == "ubuntu"], [["ubuntu", "builtin", "unknown"]])
                if change != "directory":
                    self.assertIn(["zulu", "global", "ready"], rows)
                self.assertEqual(self.calls, [["image", "list", "--format", "json"]])

    def test_help_includes_build_alongside_inventory_commands(self):
        with patch("sys.argv", ["sbx", "--help"]), redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            sbx.main()
        for verb in ("images", "build"):
            self.assertIn(f"sbx {verb}", output.getvalue())
        self.assertEqual(self.calls, [])

    def test_packaged_inputs_are_validated_before_runtime_setup(self):
        recipe = self.home / "claude/Containerfile"
        recipe.parent.mkdir()
        for data in ("FROM $BASE", "FROM sbx/codex:latest", "FROM sbx/ubuntu:latest\nCOPY extra /extra"):
            recipe.write_text(data)
            (recipe.parent / "extra").touch()
            with self.subTest(data=data), patch("sbx.image.definitions.PACKAGED", self.home), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.build("claude")
        self.assertEqual(self.calls, [])

    def test_build_uses_the_validated_bytes_after_runtime_setup(self):
        recipe = self.home / "ubuntu/Containerfile"
        recipe.parent.mkdir()
        original = (RECIPES / "ubuntu/Containerfile").read_bytes() + b"\n# captured\n"
        recipe.write_bytes(original)

        def replace_input(command, **options):
            if command[1] == "system":
                recipe.write_bytes(b"FROM $CHANGED")
            return self.container(command, **options)

        with patch("sbx.image.definitions.PACKAGED", self.home), patch("subprocess.run", side_effect=replace_input):
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.builds[0][1], original)

    def test_invalid_build_requests_do_not_prepare_runtime(self):
        for args in ((), ("../ubuntu",), ("other",), ("ubuntu", "."), ("ubuntu", "--no")):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.build(*args)
        self.assertEqual(self.calls, [])

    def test_unowned_latest_is_not_a_build_target(self):
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_occupied_stage_is_not_overwritten(self):
        self.reserved_stages = True
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_requires_definitive_absence_in_both_inspect_and_list(self):
        missing = f"Error: image not found: {UBUNTU}\n".encode()
        for response in [(1, b"", b"offline"), (2, b"", missing), (0, b"[null]", b""), (0, b"?", b"")]:
            self.inspect_result = response
            with self.subTest(response=response), self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build("ubuntu")
        self.inspect_result = (1, b"", missing)
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_only_verified_linux_arm64_sandbox_outputs_can_be_published(self):
        def corrupt(stage):
            row = self.images[stage]
            variant = row["variants"][0]
            config = variant["config"]
            {"image": row, "variant": variant, "config": config, "startup": config["config"]}[section].update(fields)

        self.on_build = corrupt
        for section, fields in [
            ("image", {"id": "b" * 64}),
            ("image", {"variants": []}),
            ("variant", {"digest": "sha256:abc"}),
            ("variant", {"platform": {"os": "linux", "architecture": "amd64"}}),
            ("config", {"os": "windows"}),
            ("config", {"rootfs": {"diff_ids": []}}),
            ("config", {"rootfs": {"type": "bogus", "diff_ids": ["sha256:" + "a" * 64]}}),
            ("startup", {"User": "root"}),
            ("startup", {"Env": {"PATH=/usr/bin": "", "HOME=/home/sandbox": ""}}),
            ("startup", {"Env": ["PATH=/usr/bin", "HOME=/home/sandbox", "HOME=/root"]}),
            ("startup", {"Env": ["PATH=/usr/bin", "HOME=/home/sandbox", "HOME=/home/sandbox"]}),
            ("startup", {"Entrypoint": ["sh", "-c"]}),
            ("startup", {"Cmd": "/bin/bash"}),
            ("startup", {"Cmd": ["/bin/bash", "-c", "id"]}),
        ]:
            self.images.clear()
            with self.subTest(fields=fields), self.assertRaisesRegex(SystemExit, "sbx/"):
                self.build("ubuntu")
        self.assertEqual(self.tags, [])

    def test_one_image_lock_excludes_competitors_after_startup(self):
        self.state.parent.mkdir(mode=0o700)
        self.state.mkdir(mode=0o700)
        lock = self.state / "locks" / "images.lock"
        lock.parent.mkdir(mode=0o700)
        lock.touch(mode=0o600)

        def check_locks(command, **options):
            if command[1] not in ("system", "host-cas"):
                with (self.state / "locks" / "startup.lock").open() as startup:
                    fcntl.flock(startup, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with lock.open() as competitor, self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=check_locks):
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.tags, [(self.builds[0][0], UBUNTU)])

    def test_tag_requires_private_durable_intent_before_mutation(self):
        record = self.state / "images" / "image-ubuntu.json"
        fsync, replace = os.fsync, os.replace
        synced = set()
        replaced = durable = previous = None

        def snapshot(path):
            info = path.stat()
            return info.st_dev, info.st_ino, path.read_bytes()

        def sync(fd):
            nonlocal durable
            fsync(fd)
            info = os.fstat(fd)
            if record.parent.exists() and os.path.samestat(info, record.parent.stat()):
                durable = replaced
            elif stat.S_ISREG(info.st_mode):
                # The writer may be write-only. Read the same inode through its directory entry.
                for path in record.parent.iterdir():
                    if os.path.samestat(info, path.stat()):
                        synced.add(snapshot(path))

        def rename(src, dst, **options):
            nonlocal replaced
            source = os.stat(src, dir_fd=options.get("src_dir_fd"))
            original = record.stat() if record.exists() else None
            replace(src, dst, **options)
            if record.exists() and os.path.samestat(source, record.stat()):
                if original:
                    self.assertFalse(os.path.samestat(original, source))
                replaced = snapshot(record)
                self.assertTrue(replaced in synced, "replaced bytes were not synced on this inode")

        def check_intent(stage, target):
            self.assertEqual((stage, target), (self.builds[-1][0], UBUNTU))
            self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
            published = snapshot(record)
            self.assertEqual(published, durable)
            intent = json.loads(published[2])
            self.assertEqual(intent["previous"], previous)
            candidate = intent["candidate"]
            self.assertEqual(candidate["stage"], stage)
            row = self.images[stage]
            variant, = row["variants"]
            identity = candidate["identity"]
            self.assertEqual(identity["index"], row["configuration"]["descriptor"]["digest"])
            self.assertEqual(identity["manifest"], variant["digest"])
            self.assertEqual(identity["layers"], variant["config"]["rootfs"]["diff_ids"])
            self.assertEqual(identity["command"], variant["config"]["config"]["Cmd"])

        self.on_tag = check_intent
        with patch("os.fsync", sync), patch("os.replace", rename):
            self.assertEqual(self.build("ubuntu"), 0)
            previous = json.loads(record.read_bytes())["current"]
            self.assertEqual(self.build("--no-config", "ubuntu"), 0)
        with patch("os.fsync", side_effect=OSError("disk error")), self.assertRaisesRegex(SystemExit, "disk error"):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 2)

    def test_refresh_requires_both_original_tags_and_digests(self):
        self.assertEqual(self.build("ubuntu"), 0)
        stage, = [source for source, _ in self.tags]
        original = json.dumps(self.images)
        for ref in (UBUNTU, stage):
            for change in ("missing", "index", "manifest"):
                self.images = json.loads(original)
                if change == "missing":
                    del self.images[ref]
                elif change == "index":
                    row = self.images[ref]
                    row["id"] = "c" * 64
                    row["configuration"]["descriptor"]["digest"] = "sha256:" + row["id"]
                else:
                    self.images[ref]["variants"][0]["digest"] = "sha256:" + "d" * 64
                with self.subTest(reference=ref, change=change), self.assertRaisesRegex(SystemExit, "sbx/"):
                    self.build("ubuntu")
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.tags, [(stage, UBUNTU)])

    def test_unsafe_ownership_record_cannot_authorize_replacement(self):
        self.assertEqual(self.build("ubuntu"), 0)
        record, = self.state.glob("images/image-*.json")
        record.chmod(0o644)
        with self.assertRaisesRegex(SystemExit, "0600"):
            self.build("ubuntu")
        record.chmod(0o600)
        record.write_text("{")
        with self.assertRaisesRegex(SystemExit, "invalid"):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_directory_instead_of_ownership_record_does_not_leak_handles(self):
        self.assertEqual(self.build("ubuntu"), 0)
        record, = self.state.glob("images/image-*.json")
        record.unlink()
        record.mkdir()
        before = set(os.listdir("/dev/fd"))
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.assertEqual(set(os.listdir("/dev/fd")), before)
        self.assertEqual(len(self.tags), 1)

    def test_unowned_latest_appearing_during_build_cannot_be_replaced(self):
        foreign = image(UBUNTU, 99)
        self.on_build = lambda stage: self.images.update({UBUNTU: foreign})
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.images[UBUNTU], foreign)
        self.assertEqual(self.tags, [])

    def test_interrupted_refresh_blocks_writers_until_exact_candidate_appears(self):
        def interrupt(source, target):
            raise SystemExit(143)

        self.assertEqual(self.build("ubuntu"), 0)
        previous = self.images[UBUNTU]
        self.on_tag = interrupt
        with self.assertRaisesRegex(SystemExit, "143"):
            self.build("ubuntu")
        (old, _), (candidate, _) = self.tags
        self.assertNotEqual(old, candidate)
        self.assertEqual(self.images[UBUNTU], previous)
        self.on_tag = lambda source, target: None
        for observed in (previous, image(UBUNTU, 99), None):
            if observed:
                self.images[UBUNTU] = observed
            else:
                del self.images[UBUNTU]
            with self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(len(self.tags), 2)
        self.tag(candidate, UBUNTU)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(len(self.tags), 3)
        self.assertEqual(self.images[old]["id"], previous["id"])
        self.assertNotEqual(self.images[UBUNTU]["id"], self.images[candidate]["id"])

    def test_failed_tag_cannot_be_retried_blindly(self):
        self.on_tag = lambda source, target: 19
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 19)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_successful_tag_must_publish_exact_verified_manifest(self):
        def change_manifest(source, target):
            self.images[source]["variants"][0]["digest"] = "sha256:" + "b" * 64

        self.on_tag = change_manifest
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_cache_hit_keeps_verified_generation_without_retagging(self):
        self.assertEqual(self.build("ubuntu"), 0)
        container = Path("/fake/container")
        with state_lock("images") as state:
            original = current_image(container, state, "ubuntu")
        self.on_build = lambda stage: self.tag(original["stage"], stage)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertNotEqual(self.builds[-1][0], original["stage"])
        self.assertEqual(self.tags, [(original["stage"], UBUNTU)])
        with state_lock("images") as state:
            self.assertEqual(current_image(container, state, "ubuntu"), original)

    def test_indistinguishable_pending_tag_is_not_proof_of_completion(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_tag = lambda source, target: 1
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        path, = self.state.glob("images/image-*.json")
        pending = json.loads(path.read_bytes())
        self.tag(UBUNTU, pending["candidate"]["stage"])
        pending["candidate"]["identity"] = pending["previous"]["identity"]
        path.write_text(json.dumps(pending))
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)

    def test_builds_missing_ubuntu_once_before_packaged_agents(self):
        for name in ("claude", "codex", "pi", "claude"):
            self.assertEqual(self.build(name), 0)
        names = ["ubuntu", "claude", "codex", "pi", "claude"]
        self.assertEqual([target for _, target in self.tags], [f"sbx/{name}:latest" for name in names])
        for name, (_, data) in zip(names, self.builds, strict=True):
            expected = (RECIPES / name / "Containerfile").read_bytes()
            self.assertEqual(data, expected.replace(UBUNTU.encode(), self.tags[0][0].encode()))

    def test_changed_parent_prevents_child_publication_and_future_consumption(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_build = lambda stage: self.images.update({UBUNTU: image(UBUNTU, 99)})
        for name in ("claude", "codex"):
            with self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build(name)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(len(self.tags), 1)

    def test_child_must_inherit_the_ordered_parent_layers(self):
        def reorder_layers(stage):
            layers = self.images[stage]["variants"][0]["config"]["rootfs"]["diff_ids"]
            layers[0], layers[1] = layers[1], layers[0]

        self.assertEqual(self.build("ubuntu"), 0)
        self.on_build = reorder_layers
        with self.assertRaisesRegex(SystemExit, "parent"):
            self.build("codex")
        self.assertEqual(len(self.tags), 1)

    def test_signalled_apple_clients_preserve_signal_status(self):
        self.inspect_result = (-2, b"", b"")
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 130)
        self.inspect_result = None
        self.build_status = -9
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 137)
        self.build_status = 0
        self.on_tag = lambda source, target: -15
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 143)

    def test_interrupted_child_pins_parent_until_complete_but_is_never_published(self):
        delayed = {}

        def interrupt(stage):
            delayed[stage] = self.images.pop(stage)
            raise SystemExit(143)

        self.assertEqual(self.build("ubuntu"), 0)
        for agent in ("claude", "pi"):
            with self.subTest(agent=agent):
                before = len(self.builds)
                self.on_build = interrupt
                with self.assertRaisesRegex(SystemExit, "143"):
                    self.build(agent)
                self.on_build = lambda stage: None
                with self.assertRaisesRegex(SystemExit, agent):
                    self.build("ubuntu")
                self.assertEqual(len(self.builds), before + 1)
                self.images.update(delayed)
                self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, UBUNTU, UBUNTU])

    def test_completed_child_failure_does_not_block_parent_refresh(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.build_status = 1
        with self.assertRaisesRegex(SystemExit, "1"):
            self.build("codex")
        self.build_status = 0
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, UBUNTU])

    def test_corrupt_previous_generation_cannot_clear_an_ambiguous_publication(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_tag = lambda source, target: 1
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.tag(*self.tags[-1])
        path, = self.state.glob("images/image-*.json")
        pending = json.loads(path.read_bytes())
        pending["previous"] = {}
        path.write_text(json.dumps(pending))
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)

    def test_failed_build_never_tags(self):
        self.build_status = 17
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 17)
        self.assertEqual(self.tags, [])

    def test_explicit_no_config_builds_the_ordinary_image(self):
        self.assertEqual(self.build("ubuntu", "--no-config"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU])

    def test_builds_packaged_ubuntu_and_tags_locally(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.calls[0][0], "system")
        (stage, recipe), = self.builds
        self.assertNotEqual(stage, UBUNTU)
        expected = Path(sbx.__file__).parent / "image/builtin/ubuntu/Containerfile"
        self.assertEqual(recipe, expected.read_bytes())
        self.assertEqual(self.tags, [(stage, UBUNTU)])
