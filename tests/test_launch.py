from contextlib import contextmanager, redirect_stderr
import fcntl
import getopt
import io
import json
import os
import subprocess
import sys
import tempfile
import termios
import tty
from unittest.mock import patch

import sbx
from workspace_runtime import MOUNTINFO, NETWORK, spawn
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
        self.alias = self.workspace
        self.created = []
        self.started = []
        self.commands = []
        self.on_boot = lambda instance: None
        self.instance = None
        self.on_create = lambda instance: None
        self.inspection = None
        self.on_start = None
        self.inspected_under_lock = set()
        self.deleted = []
        self.delete_status = 0
        self.auto_remove_during_delete = False
        self.errors = self.enterContext(tempfile.TemporaryFile())
        self.enterContext(redirect_descriptor(2, self.errors.fileno()))

    def container(self, command, **options):
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 1, b"", b"")
        _, action, *args = command
        if action == "list":
            self.assertEqual(args, ["--all", "--format", "json"])
            self.calls.append([action, *args])
            rows = [self.instance] if self.instance else []
            return subprocess.CompletedProcess(command, 0, json.dumps(rows).encode(), b"")
        if action not in ("create", "inspect", "start", "exec", "delete"):
            return super().container(command, **options)
        self.calls.append([action, *args])
        if action == "delete":
            self.assertEqual(args, ["--force", self.created[-1][0]])
            self.assertIsNotNone(self.instance)
            self.deleted.append(args[1])
            if not self.delete_status or self.auto_remove_during_delete:
                (self.home / ("network-" + args[1])).unlink(missing_ok=True)
                self.instance = None
            if self.auto_remove_during_delete:
                return subprocess.CompletedProcess(command, 1, b"", b"already removed")
            return subprocess.CompletedProcess(command, self.delete_status, b"", b"failed" if self.delete_status else b"")
        if action == "start":
            with (self.state / "images.lock").open() as competitor:
                fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(args, [self.instance["id"]])
            self.started.append(self.instance["id"])
            self.instance["status"]["state"] = "running"
            self.on_boot(self.instance)
            return subprocess.CompletedProcess(command, 0)
        if action == "exec":
            name = self.instance["id"]
            self.assertEqual(self.instance["status"]["state"], "running")
            if args[0] == name and args[-1] == "/proc/self/mountinfo":
                return subprocess.CompletedProcess(command, 0, MOUNTINFO, b"")
            self.assertEqual(args[:5], ["-it", name, "/usr/bin/setpriv", "--no-new-privs", "--"])
            self.assertTrue((self.home / ("network-" + name)).exists())
            self.commands.append(args[5:])
            return subprocess.CompletedProcess(command, self.on_start() if self.on_start else 37)
        if action == "inspect":
            if not self.created:
                return subprocess.CompletedProcess(command, 1, b"", f"Error: container not found: {args[0]}\n".encode())
            self.assertEqual(args, [self.created[-1][0]])
            with (self.state / "images.lock").open() as competitor:
                try:
                    fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.inspected_under_lock.add(args[0])
            if self.instance is None:
                return subprocess.CompletedProcess(command, 1, b"", f"Error: container not found: {args[0]}\n".encode())
            if self.inspection:
                return subprocess.CompletedProcess(command, *self.inspection)
            return subprocess.CompletedProcess(command, 0, json.dumps([self.instance]).encode(), b"")

        with (self.state / "images.lock").open() as competitor, self.assertRaises(BlockingIOError):
            fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        flags, (stage, *argv) = getopt.getopt(args, "itu:w:", [
            "tty", "interactive", "init", "rm", "name=", "label=", "platform=", "mount=", "workdir=", "user=",
            "entrypoint=", "network=", "dns=", "cap-add=", "read-only-path=",
        ])
        aliases = {"-i": "--interactive", "-t": "--tty", "-u": "--user", "-w": "--workdir"}
        values = {aliases.get(key, key): value for key, value in flags}
        self.assertEqual(len(flags), len(values))
        self.assertEqual(values.get("--network"), "none")
        self.assertEqual(values.get("--dns"), "192.168.127.1")
        self.assertEqual(values.get("--cap-add"), "NET_ADMIN")
        self.assertIn("--init", values)
        self.assertNotIn("--tty", values)
        self.assertNotIn("--interactive", values)
        self.assertEqual([values["--entrypoint"], *argv], ["/usr/bin/sleep", "infinity"])
        self.assertEqual(values["--platform"], "linux/arm64")
        self.assertEqual(values["--user"], "sandbox")
        self.assertEqual(values["--workdir"], "/workspace")
        self.assertCountEqual(values["--mount"].split(","), ["type=bind", "source=.", "target=/workspace"])
        self.assertIn(options["cwd"], (self.workspace, self.alias))
        name = values["--name"]
        key, token = values["--label"].split("=", 1)
        self.assertTrue(key and token and name and token not in name)
        self.created.append((name, token, stage))
        # Apple Container 1.8 inspect, omitting unrelated resources.
        self.instance = {
            "id": name, "status": {"state": "stopped", "networks": []},
            "configuration": {
                "id": name, "labels": {key: token}, "useInit": True,
                "networks": [], "capAdd": ["CAP_NET_ADMIN"], "capDrop": [],
                "dns": {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []},
                "image": {"reference": "docker.io/" + stage, "descriptor": self.images[stage]["configuration"]["descriptor"].copy()},
                "platform": {"os": "linux", "architecture": "arm64"},
                "initProcess": {
                    "executable": values["--entrypoint"], "arguments": argv, "workingDirectory": "/workspace",
                    "user": {"raw": {"userString": "sandbox"}}, "terminal": False,
                    "environment": ["PATH=/usr/bin", "HOME=/home/sandbox"],
                },
                "mounts": [{"type": {"virtiofs": {}}, "source": str(self.workspace), "destination": "/workspace", "options": []}],
                "ssh": False, "publishedSockets": [], "publishedPorts": [], "readOnly": False,
                "readonlyPaths": [value for flag, value in flags if flag == "--read-only-path"],
            },
        }
        status = self.on_create(self.instance)
        return subprocess.CompletedProcess(command, status or 0, (name + "\n").encode())

    def gateway(self, command, **options):
        self.assertEqual(list(map(str, command)), ["/fake/sbx-network", "/fake/container", self.started[-1]])
        self.assertEqual(self.calls[-1], ["inspect", self.started[-1]])
        self.helper = spawn([sys.executable, "-I", "-c", NETWORK, *command[1:]], **options)
        return self.helper

    def launch(self, *args):
        with patch("sys.argv", ["sbx", *map(str, args)]), patch("subprocess.Popen", self.gateway):
            return sbx.main()


class LaunchTests(LaunchCase):
    def test_first_use_builds_parents_once_and_attaches_to_fresh_verified_instances(self):
        for args in [
            ("--ephemeral", "-w", self.workspace, "codex"), ("codex", "--ephemeral", "--workspace", self.workspace),
            ("claude", "-w", self.workspace, "--ephemeral"), ("ubuntu", "--workspace", self.workspace, "--ephemeral"),
        ]:
            self.assertEqual(self.launch(*args), 37)
        self.assertEqual([alias for _, alias in self.tags], ["sbx/ubuntu:latest", "sbx/codex:latest", "sbx/claude:latest"])
        ubuntu, codex, claude = [stage for stage, _ in self.tags]
        names, tokens, stages = zip(*self.created)
        self.assertEqual(stages, (codex, codex, claude, ubuntu))
        self.assertEqual(self.commands, [["codex"], ["codex"], ["claude"], ["/bin/bash"]])
        self.assertEqual(len(set(names)), 4)
        self.assertEqual(len(set(tokens)), 4)
        self.assertEqual(self.inspected_under_lock, set(names))
        self.assertEqual(self.started, list(names))
        self.assertEqual(self.deleted, list(names))
        for name in names:
            self.assertLess(self.calls.index(["inspect", name]), self.calls.index(["start", name]))

    def test_case_alias_accepts_physical_mount_source_for_disposable(self):
        alias = self.workspace.with_name(self.workspace.name.swapcase())
        if not alias.exists():
            self.skipTest("case-sensitive filesystem has no case alias")
        self.assertTrue(alias.samefile(self.workspace))
        self.alias = alias
        # Apple resolves source=. in the child, using the physical cwd spelling.
        with subprocess.Popen(["/bin/pwd", "-P"], cwd=alias, stdout=subprocess.PIPE) as child:
            physical, _ = child.communicate(timeout=3)
            self.assertEqual(child.returncode, 0)
        self.assertEqual(physical.decode().rstrip("\n"), str(self.workspace))
        self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", alias), 37)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.deleted, self.started)

    def test_user_image_requires_an_explicit_build(self):
        self.write_recipe("dev")
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            self.launch("--ephemeral", "dev", "-w", self.workspace)
        self.assertIn("`sbx build dev`", error.getvalue())
        self.assertEqual(self.calls, [])

    def test_user_launch_uses_the_built_command_without_loading_a_recipe(self):
        def custom_command(stage):
            config = self.images[stage]["variants"][0]["config"]["config"]
            config["Cmd"] = ["/bin/bash", "--noprofile", "-i"]

        self.on_build = custom_command
        recipe = self.write_recipe("dev", USER_RECIPE.replace(b'"/bin/bash"]', b'"/bin/bash", "--noprofile", "-i"]'))
        self.assertEqual(self.build("dev", "--no-config"), 0)
        recipe.unlink()
        self.assertEqual(self.launch("dev", "--ephemeral", "-w", self.workspace), 37)
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.created[0][2], self.tags[0][0])
        self.assertEqual(self.commands, [["/bin/bash", "--noprofile", "-i"]])

    def test_user_generation_lost_during_setup_is_not_rebuilt(self):
        self.write_recipe("dev")
        self.assertEqual(self.build("dev"), 0)

        def lose_record(command, **options):
            if command[1] == "system":
                self.images.clear()
                for record in self.state.glob("*.json"):
                    record.unlink()
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=lose_record), self.assertRaises(SystemExit):
            self.launch("dev", "--ephemeral", "-w", self.workspace)
        self.assertEqual(self.images, {})
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.created, [])

    def test_only_the_requested_instance_can_start(self):
        def corrupt(instance):
            config = instance["configuration"]
            sections = {
                "instance": instance, "config": config, "image": config["image"],
                "process": config["initProcess"], "mount": config["mounts"][0],
            }
            sections[section].update(change)

        self.on_create = corrupt
        for section, change in [
            ("instance", {"id": "other"}), ("instance", {"status": {"state": "running", "networks": []}}),
            ("config", {"id": "other"}), ("config", {"labels": {}}), ("config", {"useInit": False}),
            ("config", {"platform": {"architecture": "amd64", "os": "linux"}}),
            ("config", {"platform": {"architecture": "arm64", "os": "windows"}}),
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
            with self.subTest(section=section, change=change), self.assertRaises(SystemExit):
                self.launch("ubuntu", "--ephemeral", "-w", self.workspace)
        self.assertEqual(self.started, [])

    def test_disposable_network_drift_blocks_gateway_and_command(self):
        for phase in ("create", "boot"):
            def change_network(instance):
                instance["status"]["networks"] = [{"network": "default"}]

            self.on_create = change_network if phase == "create" else lambda instance: None
            self.on_boot = change_network if phase == "boot" else lambda instance: None
            with self.subTest(phase=phase):
                with self.assertRaisesRegex(SystemExit, "network"):
                    self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
                self.assertEqual(len(self.started), int(phase == "boot"))
                self.assertFalse((self.home / "calls").exists())
                self.assertEqual(self.commands, [])
                self.assertEqual(self.deleted[-1], self.created[-1][0])

    def test_extra_mount_blocks_start(self):
        def add_mount(instance):
            instance["configuration"]["mounts"].append({"source": str(self.home), "destination": "/extra"})

        self.on_create = add_mount
        with self.assertRaises(SystemExit):
            self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.started, [])

    def test_requires_owned_unchanged_generation_before_create(self):
        self.build("ubuntu")
        stage, alias = self.tags[0]
        self.images[stage]["variants"][0]["digest"] = "sha256:" + "b" * 64
        with self.assertRaises(SystemExit):
            self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.created, [])
        self.assertEqual(self.tags, [(stage, alias)])

    def test_stage_manifest_cannot_change_during_create(self):
        def replace_manifest(instance):
            stage = self.tags[0][0]
            self.images[stage]["variants"][0]["digest"] = "sha256:" + "b" * 64

        self.on_create = replace_manifest
        with self.assertRaises(SystemExit):
            self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.started, [])

    def test_recheck_directory_identity_after_build_and_before_start(self):
        def replace_workspace(_):
            self.workspace.rename(self.home / f"original-{len(self.created)}")
            self.workspace.mkdir()

        self.on_build = replace_workspace
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.created, [])
        self.on_create = replace_workspace
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.started, [])

    def test_ambiguous_or_failed_inspect_blocks_start(self):
        for result in [(0, b"?", b""), (0, b"[{}]", b""), (0, b"[null]", b""),
                       (0, b"[{}, {}]", b""), (1, b"", b"offline")]:
            self.inspection = result
            with self.subTest(result=result), self.assertRaises(SystemExit):
                self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
        self.assertEqual(self.started, [])

    def test_managed_attach_restores_terminal_settings_and_blocking(self):
        def enter_raw_mode():
            tty.setraw(0)
            os.set_blocking(0, False)
            return 0

        self.on_start = enter_raw_mode
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        self.enterContext(redirect_descriptor(0, slave))
        settings = termios.tcgetattr(slave)
        self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 0)
        self.assertEqual(termios.tcgetattr(slave), settings)
        self.assertTrue(os.get_blocking(slave))

    def test_interrupted_create_and_failed_attach_delete_only_their_own_instance(self):
        def interrupt(instance):
            raise SystemExit(143)

        self.on_create = interrupt
        with self.assertRaises(SystemExit) as interrupted:
            self.launch("ubuntu", "--ephemeral", "-w", self.workspace)
        self.assertEqual(interrupted.exception.code, 143)
        self.assertEqual(self.started, [])
        self.on_create = lambda instance: None
        self.on_start = lambda: 1
        self.assertEqual(self.launch("ubuntu", "--ephemeral", "-w", self.workspace), 1)
        self.on_start = lambda: -9
        with self.assertRaises(SystemExit) as killed:
            self.launch("ubuntu", "--ephemeral", "-w", self.workspace)
        self.assertEqual(killed.exception.code, 137)
        self.assertEqual(self.deleted, [name for name, *_ in self.created])

    def test_already_removed_guest_has_no_false_cleanup_warning(self):
        def remove_guest():
            (self.home / ("network-" + self.instance["id"])).unlink()
            self.instance = None
            return 37

        self.on_start = remove_guest
        self.assertEqual(self.launch("ubuntu", "--ephemeral", "-w", self.workspace), 37)
        self.assertEqual(self.deleted, [])
        self.on_start = lambda: 37
        self.auto_remove_during_delete = True
        self.assertEqual(self.launch("ubuntu", "--ephemeral", "-w", self.workspace), 37)
        self.assertEqual(self.errors.tell(), 0)

    def test_create_collision_never_starts_or_deletes_the_existing_container(self):
        def collision(instance):
            instance["configuration"]["labels"] = {}
            return 17

        self.on_create = collision
        with self.assertRaises(SystemExit) as failure:
            self.launch("ubuntu", "--ephemeral", "-w", self.workspace)
        self.assertEqual(failure.exception.code, 17)
        self.assertEqual(self.started, [])
        self.assertEqual(self.deleted, [])

    def test_failed_cleanup_after_guest_success_returns_failure(self):
        self.delete_status = 1
        self.on_start = lambda: 0
        self.assertEqual(self.launch("ubuntu", "--ephemeral", "-w", self.workspace), 1)
        self.assertEqual(self.deleted, [self.instance["id"]])
        self.assertIsNotNone(self.helper.poll(), "gateway still running after failed deletion")
        self.errors.seek(0)
        self.assertIn(self.instance["id"], self.errors.read().decode())

    def test_failed_cleanup_reports_the_leftover_without_hiding_guest_status(self):
        self.delete_status = 1
        self.on_start = lambda: 37
        self.assertEqual(self.launch("ubuntu", "--ephemeral", "-w", self.workspace), 37)
        sys.stderr.flush()
        self.errors.seek(0)
        self.assertIn(self.created[-1][0], self.errors.read().decode())

    def test_interrupted_attach_must_recheck_ownership_before_cleanup(self):
        def replaced():
            labels = self.instance["configuration"]["labels"]
            labels[next(iter(labels))] = "not-ours"
            raise SystemExit(130)

        self.on_start = replaced
        with self.assertRaises(SystemExit) as interrupted:
            self.launch("--ephemeral", "codex", "-w", self.workspace)
        self.assertEqual(interrupted.exception.code, 130)
        self.assertEqual(self.deleted, [])
        self.assertIsNotNone(self.helper.poll(), "gateway still running after ownership changed")

    def test_missing_packaged_image_build_failure_is_not_a_stock_fallback(self):
        self.build_status = 19
        ubuntu = (RECIPES / "ubuntu/Containerfile").read_bytes()
        for args in [
            ("-w", self.workspace),
            ("--ephemeral", "ubuntu", "-w", self.workspace),
            ("ubuntu", "--ephemeral", "-w", self.workspace),
            ("ubuntu", "-w", self.workspace, "--ephemeral"),
        ]:
            with self.subTest(args=args):
                self.builds.clear()
                with self.assertRaises(SystemExit) as failure:
                    self.launch(*args)
                self.assertEqual(failure.exception.code, 19)
                self.assertEqual([recipe for _, recipe in self.builds], [ubuntu])
        self.assertFalse(any(call[0] in ("run", "create", "start") for call in self.calls))

    def test_workspace_must_be_accessible_before_preparing_an_image(self):
        self.workspace.chmod(0o600)
        self.addCleanup(self.workspace.chmod, 0o700)
        if os.access(self.workspace, os.X_OK):  # A privileged account can still enter the directory.
            self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 37)
        else:
            with self.assertRaises(SystemExit):
                self.launch("--ephemeral", "ubuntu", "-w", self.workspace)
            self.assertEqual(self.calls, [])

    def test_invalid_launch_requests_do_not_access_container(self):
        for args in [
            ("--ephemeral", "-w", self.workspace, "--ephemeral"),
            ("--ephemeral", "codex", "--ephemeral", "-w", self.workspace),
            ("--ephemeral", "unknown", "-w", self.workspace),
            ("codex", "-w", self.workspace, "extra", "--ephemeral"),
            ("--ephemeral", "codex", "-w", self.home), ("--ephemeral", "codex", "-w", ""),
            ("--ephemeral", "codex", "-w", self.home / "missing"),
        ]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                self.calls.clear()
                with self.assertRaises(SystemExit):
                    self.launch(*args)
                self.assertEqual(self.calls, [])
