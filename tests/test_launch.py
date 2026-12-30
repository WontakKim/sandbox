from contextlib import contextmanager, redirect_stderr
import io
import json
import os
import subprocess
import sys
import termios
import tty
from unittest.mock import patch

import sbx
from workspace_runtime import Container, archive, isolated_foreground
from test_build import BuildCase, RECIPES, USER_RECIPE


@contextmanager
def redirect_descriptor(descriptor, target):
    original = os.dup(descriptor)
    try:
        os.dup2(target, descriptor)
        yield
    finally:
        os.dup2(original, descriptor)
        os.close(original)


class LaunchCase(BuildCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.home / "project:files,readonly=1 $HOME"
        self.workspace.mkdir()
        self.runtime = Container()
        self.enterContext(self.runtime.tools())
        self.enterContext(patch("sbx.runtime.ownership.foreground", isolated_foreground))
        self.runtime.status = 37
        self.on_create = lambda instance: None
        self.on_boot = lambda instance: None

    def events(self, action):
        log = self.home / "calls"
        if not log.exists():
            return []
        return [args[1] for line in log.read_text().splitlines() if (args := json.loads(line))[0] == action]

    @property
    def commands(self):
        return [command for _, command in self.runtime.guest_commands]

    def assert_workloads(self, *stages):
        self.assertEqual([event["identity"]["index"] for event in self.events("ensure")],
                         [self.images[stage]["configuration"]["descriptor"]["digest"] for stage in stages])

    def container(self, command, **options):
        if command[1] == "build":
            result = super().container(command, **options)
            if not result.returncode:
                stage = command[command.index("--tag") + 1]
                variant = self.images[stage]["variants"][0]
                self.runtime.set_image_layers(*(archive([]) for _ in variant["config"]["rootfs"]["diff_ids"]))
                variant["digest"] = self.runtime.manifest
                self.runtime.manifest = None
            return result
        if command[1] in ("image", "host-cas", "system") and command[1:3] != ["image", "save"]:
            return super().container(command, **options)
        if command[1] in ("workspace-images", "workspace-verify", "workspace-create"):
            # Both tool doubles inspect the same staged images.
            for stage, row in self.images.items():
                (self.home / ("tag-" + stage.replace("/", "-"))).write_text(json.dumps(row))
        result = self.runtime(command, **options)
        if command[1] in ("workspace-create", "start") and not result.returncode:
            name = json.loads(options["input"])["run"]["id"] if command[1] == "workspace-create" else command[2]
            path = self.home / ("vm-" + name)
            instance = json.loads(path.read_text())
            callback = self.on_create if command[1] == "workspace-create" else self.on_boot
            callback(instance)
            path.write_text(json.dumps(instance))
        return result

    def launch(self, *args):
        with patch("sys.argv", ["sbx", *map(str, args)]), patch("subprocess.Popen", self.runtime.client):
            return sbx.main()


class LaunchTests(LaunchCase):
    def test_first_use_builds_parents_once_and_attaches_to_fresh_verified_instances(self):
        for args in [
            ("-w", self.workspace, "codex"), ("codex", "--workspace", self.workspace),
            ("claude", "-w", self.workspace), ("ubuntu", "--workspace", self.workspace),
        ]:
            self.assertEqual(self.launch(*args), 37)
        self.assertEqual([alias for _, alias in self.tags], ["sbx/ubuntu:latest", "sbx/codex:latest", "sbx/claude:latest"])
        ubuntu, codex, claude = [stage for stage, _ in self.tags]
        self.assert_workloads(codex, codex, claude, ubuntu)
        self.assertEqual(self.commands, [["codex"], ["codex"], ["claude"], ["/bin/bash"]])
        runs = [entry["run"] for entry in self.events("workspace-create")]
        names = [run["id"] for run in runs]
        self.assertEqual(len(set(names)), 4)
        self.assertEqual(len({run["token"] for run in runs}), 4)
        self.assertEqual(self.events("start"), names)
        self.assertEqual(self.events("delete"), names)
        events = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
        for name in names:
            self.assertLess(events.index(["inspect", name]), events.index(["start", name]))

    def test_case_alias_accepts_physical_mount_source(self):
        alias = self.workspace.with_name(self.workspace.name.swapcase())
        if not alias.exists():
            self.skipTest("case-sensitive filesystem has no case alias")
        self.assertTrue(alias.samefile(self.workspace))
        with subprocess.Popen(["/bin/pwd", "-P"], cwd=alias, stdout=subprocess.PIPE) as child:
            physical, _ = child.communicate(timeout=3)
            self.assertEqual(child.returncode, 0)
        self.assertEqual(physical.decode().rstrip("\n"), str(self.workspace))
        self.assertEqual(self.launch("ubuntu", "-w", alias), 37)
        self.assertEqual([event["workspace"] for event in self.events("workspace-create")], [str(self.workspace)])
        self.assertEqual(len(self.events("start")), 1)
        self.assertEqual(self.events("delete"), self.events("start"))

    def test_user_image_requires_an_explicit_build(self):
        self.write_recipe("dev")
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            self.launch("dev", "-w", self.workspace)
        self.assertIn("`sbx build dev`", error.getvalue())
        self.assertEqual(self.calls, [])

    def test_user_launch_uses_the_built_command_without_loading_a_recipe(self):
        def custom_command(stage):
            if not stage.startswith("sbx/dev:"):
                return
            config = self.images[stage]["variants"][0]["config"]["config"]
            config["Cmd"] = ["/bin/bash", "--noprofile", "-i"]

        self.on_build = custom_command
        recipe = self.write_recipe("dev", USER_RECIPE.replace(b'"/bin/bash"]', b'"/bin/bash", "--noprofile", "-i"]'))
        self.assertEqual(self.build("dev", "--no-config"), 0)
        recipe.unlink()
        self.assertEqual(self.launch("dev", "-w", self.workspace), 37)
        self.assertEqual([alias for _, alias in self.tags], ["sbx/dev:latest", "sbx/ubuntu:latest"])
        self.assert_workloads(self.tags[0][0])
        self.assertEqual(self.commands, [["/bin/bash", "--noprofile", "-i"]])
        arguments = ["-c", "printf '%s' \"$1\"", "probe", "two words", "--", "-i", "--help", ""]
        self.assertEqual(self.launch("shell", "dev", "-w", self.workspace, "--", *arguments), 37)
        self.assertEqual(self.commands[-1], ["/bin/bash", *arguments])
        self.assertEqual(self.launch("dev", "-w", self.workspace), 37)
        self.assertEqual(self.commands[-1], ["/bin/bash", "--noprofile", "-i"])
        self.assert_workloads(*[self.tags[0][0]] * 3)

    def test_user_generation_lost_during_setup_is_not_rebuilt(self):
        self.write_recipe("dev")
        self.assertEqual(self.build("dev"), 0)

        def lose_record(command, **options):
            if command[1] == "system":
                self.images.clear()
                for record in self.state.rglob("*.json"):
                    record.unlink()
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=lose_record), self.assertRaises(SystemExit):
            self.launch("dev", "-w", self.workspace)
        self.assertEqual(self.images, {})
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.events("workspace-create"), [])

    def test_only_the_requested_instance_can_start(self):
        def corrupt(instance):
            config = instance["configuration"]
            sections = {
                "instance": instance, "config": config, "image": config["image"], "platform": config["platform"],
                "process": config["initProcess"], "mount": config["mounts"][0],
            }
            sections[section].update(change)

        self.on_create = corrupt
        for section, change in [
            ("instance", {"id": "other"}), ("instance", {"status": {"state": "running", "networks": []}}),
            ("config", {"id": "other"}), ("config", {"labels": {}}), ("config", {"useInit": False}),
            ("platform", {"architecture": "amd64"}), ("platform", {"os": "windows"}),
            ("image", {"reference": "docker.io/sbx/ubuntu:latest"}),
            ("image", {"descriptor": {"digest": "sha256:" + "a" * 64}}),
            ("process", {"user": {"raw": {"userString": "root"}}}),
            ("process", {"environment": ["PATH=/bin", "HOME=/root"]}),
            ("process", {"environment": ["PATH=/bin", "HOME=/home/sandbox", "HOME=/home/sandbox"]}),
            ("process", {"environment": {"PATH=/bin": "", "HOME=/home/sandbox": ""}}),
            ("process", {"environment": ["HOME=/home/sandbox", "PATH="]}),
            ("process", {"environment": ["HOME=/home/sandbox", "PATH=.:/usr/bin"]}),
            ("process", {"environment": ["HOME=/home/sandbox", "PATH=/bin:/workspace/tools"]}),
            ("process", {"environment": ["HOME=/home/sandbox", "PATH=/usr/bin::/bin"]}),
            ("process", {"executable": "sh"}), ("process", {"arguments": ["-c", "id"]}),
            ("process", {"terminal": True}), ("process", {"workingDirectory": "/"}),
            ("mount", {"source": str(self.home)}), ("mount", {"destination": "/tmp"}),
            ("mount", {"type": {"volume": {}}}), ("mount", {"options": ["ro"]}),
            ("config", {"ssh": True}), ("config", {"publishedSockets": [{}]}),
            ("config", {"publishedPorts": [{}]}), ("config", {"readOnly": True}),
        ]:
            with self.subTest(section=section, change=change):
                self.workspace = self.home / f"project-{len(self.events('workspace-create'))}"
                self.workspace.mkdir()
                before = len(self.events("workspace-create"))
                with self.assertRaises(SystemExit):
                    self.launch("ubuntu", "-w", self.workspace)
                self.assertEqual(len(self.events("workspace-create")), before + 1)
        self.assertFalse(self.events("start"))

    def test_network_drift_blocks_gateway_and_command(self):
        for phase in ("create", "boot"):
            def change_network(instance):
                instance["status"]["networks"] = [{"network": "default"}]

            self.on_create = change_network if phase == "create" else lambda instance: None
            self.on_boot = change_network if phase == "boot" else lambda instance: None
            with self.subTest(phase=phase):
                workspace = self.home / phase
                workspace.mkdir()
                with self.assertRaisesRegex(SystemExit, "verify"):
                    self.launch("ubuntu", "-w", workspace)
                self.assertEqual(len(self.events("start")), int(phase == "boot"))
                self.assertFalse(self.events("network"))
                self.assertEqual(self.commands, [])

    def test_extra_mount_blocks_start(self):
        def add_mount(instance):
            instance["configuration"]["mounts"].append({"source": str(self.home), "destination": "/extra"})

        self.on_create = add_mount
        with self.assertRaises(SystemExit):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(self.events("start"), [])

    def test_requires_owned_unchanged_generation_before_create(self):
        self.build("ubuntu")
        stage, alias = self.tags[0]
        self.images[stage]["variants"][0]["digest"] = "sha256:" + "b" * 64
        with self.assertRaises(SystemExit):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(self.events("workspace-create"), [])
        self.assertEqual(self.tags, [(stage, alias)])

    def test_stage_manifest_cannot_change_during_create(self):
        def replace_manifest(instance):
            stage = self.tags[0][0]
            self.images[stage]["variants"][0]["digest"] = "sha256:" + "b" * 64

        self.on_create = replace_manifest
        with self.assertRaises(SystemExit):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(self.events("start"), [])

    def test_recheck_directory_identity_after_build_and_before_start(self):
        def replace_workspace(_):
            self.workspace.rename(self.home / f"original-{len(self.events('workspace-create'))}")
            self.workspace.mkdir()

        self.on_build = replace_workspace
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(self.events("workspace-create"), [])
        self.on_create = replace_workspace
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.events("workspace-create")), 1)
        self.assertEqual(self.events("start"), [])

    def test_ambiguous_or_failed_inspect_blocks_start(self):
        def inspect(command, **options):
            if command[1] == "inspect":
                inspections.append(command[2])
                return subprocess.CompletedProcess(command, *result)
            return self.container(command, **options)

        for index, result in enumerate([(0, b"?", b""), (0, b"[{}]", b""), (0, b"[null]", b""),
                                        (0, b"[{}, {}]", b""), (1, b"", b"offline")]):
            workspace = self.home / f"project-{index}"
            workspace.mkdir()
            inspections = []
            with self.subTest(result=result), patch("subprocess.run", side_effect=inspect):
                with self.assertRaises(SystemExit):
                    self.launch("ubuntu", "-w", workspace)
                self.assertTrue(inspections)
        self.assertFalse(self.events("start"))

    def test_create_collision_never_starts_or_deletes_the_existing_container(self):
        foreign = {"configuration": {"labels": {"sbx.instance": "other"}}}

        def occupy_name(event):
            if event[0] == "workspace-create":
                foreign["id"] = event[1]["run"]["id"]
                (self.home / ("vm-" + foreign["id"])).write_text(json.dumps(foreign))

        self.runtime.before = occupy_name
        with self.assertRaisesRegex(SystemExit, "workspace-create"):
            self.launch("ubuntu", "-w", self.workspace)
        self.assertEqual(json.loads((self.home / ("vm-" + foreign["id"])).read_text()), foreign)
        for action in ("start", "stop", "delete"):
            self.assertFalse(self.events(action))

    def test_failed_or_foreign_inspection_blocks_deletion_without_losing_guest_status(self):
        def inspect(command, **options):
            result = self.container(command, **options)
            if command[1] != "inspect" or command[2] not in self.events("stop"):
                return result
            if scenario == "unavailable":
                raise FileNotFoundError
            if scenario == "failed":
                return subprocess.CompletedProcess(command, 1, b"", b"offline")
            if scenario == "other-missing":
                return subprocess.CompletedProcess(command, 1, b"", b"Error: container not found: other\n")
            row, = json.loads(result.stdout)
            if scenario == "multiple":
                result.stdout = json.dumps([row, row]).encode()
            elif scenario == "duplicate-id":
                result.stdout = b'[{"id":"other",' + result.stdout[2:]
            elif scenario == "unreadable":
                result.stdout = b"?"
            elif scenario == "deeply-nested":
                result.stdout = b"[" * (2 * sys.getrecursionlimit())
            else:
                target = row
                *parents, field = scenario.split("/")
                for key in parents:
                    target = target[key]
                if field in ("sbx.instance", "sbx.project"):
                    target[field] = "a" * 64 if target[field] != "a" * 64 else "b" * 64
                else:
                    target[field] = None
                result.stdout = json.dumps([row]).encode()
            return result

        self.runtime.status = 137
        for scenario in ("id", "configuration/id", "configuration", "configuration/labels",
                         "configuration/labels/sbx.instance", "configuration/labels/sbx.project",
                         "multiple", "duplicate-id", "unreadable", "deeply-nested", "failed", "other-missing", "unavailable"):
            workspace = self.home / scenario.replace("/", "-")
            workspace.mkdir()
            with (self.subTest(scenario=scenario), patch("subprocess.run", side_effect=inspect),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(self.launch("-w", workspace), 137)
                self.assertIn("cleanup", errors.getvalue())
                self.assertIn(self.events("workspace-create")[-1]["sandbox"], errors.getvalue())
                self.assertFalse(self.events("delete"))

    def test_managed_attach_restores_terminal_settings_and_blocking(self):
        def enter_raw_mode(command, environment):
            tty.setraw(0)
            os.set_blocking(0, False)
            return 0

        self.runtime.on_guest = enter_raw_mode
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.enterContext(redirect_descriptor(0, slave))
        settings = termios.tcgetattr(slave)
        self.assertEqual(self.launch("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(termios.tcgetattr(slave), settings)
        self.assertTrue(os.get_blocking(slave))

    def test_missing_packaged_image_build_failure_is_not_a_stock_fallback(self):
        self.build_status = 19
        ubuntu = (RECIPES / "ubuntu/Containerfile").read_bytes()
        for args in [
            ("-w", self.workspace),
            ("ubuntu", "-w", self.workspace),
            ("-w", self.workspace, "ubuntu"),
        ]:
            with self.subTest(args=args):
                self.builds.clear()
                with self.assertRaises(SystemExit) as failure:
                    self.launch(*args)
                self.assertEqual(failure.exception.code, 19)
                self.assertEqual([recipe for _, recipe in self.builds], [ubuntu])
        self.assertFalse(self.events("workspace-create"))
        self.assertFalse(self.events("start"))
        self.assertFalse(self.commands)

    def test_workspace_must_be_accessible_before_preparing_an_image(self):
        self.workspace.chmod(0o600)
        self.addCleanup(self.workspace.chmod, 0o700)
        if os.access(self.workspace, os.X_OK):  # A privileged account can still enter the directory.
            self.assertEqual(self.launch("ubuntu", "-w", self.workspace), 37)
        else:
            with self.assertRaises(SystemExit):
                self.launch("ubuntu", "-w", self.workspace)
            self.assertEqual(self.calls, [])

    def test_invalid_launch_requests_do_not_access_container(self):
        for args in [
            ("unknown", "-w", self.workspace),
            ("codex", "-w", self.workspace, "extra"),
            ("codex", "-w", self.home), ("codex", "-w", ""),
            ("codex", "-w", self.home / "missing"),
        ]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                self.calls.clear()
                with self.assertRaises(SystemExit):
                    self.launch(*args)
                self.assertEqual(self.calls, [])
