import getopt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from workspace_runtime import NETWORK


SYSTEM_STATUS = ["system", "status", "--format", "json"]
SYSTEM_START = ["system", "start", "--enable-kernel-install"]
INSTALL_KERNEL = ["system", "kernel", "set", "--recommended"]


CONTAINER_SETUP = """
import json
import os
from pathlib import Path
import signal
import sys

def signal_launcher(signum):
    parent = os.getppid()
    if parent > 1 and parent != int(os.environ["TEST_PID"]):
        os.kill(parent, signum)

arguments = sys.argv[1:]
if arguments == ["host-cas"] and Path(sys.argv[0]).name == "sbx-builder":
    sys.exit(0)
root = Path(__file__).parent
app_root = root / "runtime"
kernel = app_root / "kernels/default.kernel-arm64"
with (root / "calls").open("a") as log:
    print(json.dumps(arguments), file=log)
if arguments == ["system", "status", "--format", "json"]:
    if "INTERRUPT_SETUP" in os.environ:
        signal_launcher(signal.SIGINT)
    if kernel.exists():
        print(json.dumps({"status": "running", "paths": {"appRoot": str(app_root)}}))
        sys.exit(0)
    print(os.environ["STATUS_JSON"])
    sys.exit(int(os.environ["STATUS_CODE"]))
if arguments[:2] in (["system", "start"], ["system", "kernel"]) and "FAIL_SETUP" in os.environ:
    sys.exit("kernel download failed")
if arguments == ["system", "start", "--enable-kernel-install"]:
    kernel.parent.mkdir(parents=True, exist_ok=True)
    kernel.touch()
if arguments == ["system", "kernel", "set", "--recommended"]:
    if "REPLACE_WORKSPACE" in os.environ:
        workspace = Path(os.environ["REPLACE_WORKSPACE"])
        workspace.rename(root / "original")
        workspace.mkdir()
    if "LINK_PRIVATE_ROOT" in os.environ:
        private = Path.home() / ".sbx"
        if private.exists():
            private.rename(root / "original-private")
        private.symlink_to(os.environ["LINK_PRIVATE_ROOT"])
calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
if arguments == ["list", "--all", "--format", "json"]:
    print("[]")
    sys.exit()
if arguments[0] == "exec" and arguments[1] != "-it" and arguments[-1] == "/proc/self/mountinfo":
    sys.path.insert(0, tests)
    from workspace_runtime import MOUNTINFO
    sys.stdout.buffer.write(MOUNTINFO)
    sys.exit()
launched = any(call[:2] == ["exec", "-it"] for call in calls)
if launched and arguments[0] == os.environ.get("DISAPPEAR_AFTER"):
    Path(__file__).unlink()
if arguments[0] == "create":
    (root / "source").write_text(os.getcwd())
if arguments[0] == "inspect":
    run = next(call for call in calls if call[0] == "create")
    name = run[run.index("--name") + 1]
    assert arguments == ["inspect", name]
    if ["delete", "--force", name] in calls and os.environ.get("DELETE") in (None, "race"):
        sys.exit(f"Error: container not found: {name}")
    key, token = run[run.index("--label") + 1].split("=", 1)
    image = json.loads((Path.home() / ("tag-" + run[-2].replace("/", "-"))).read_text())["configuration"]
    config = {
        "id": name, "labels": {key: token}, "useInit": True,
        "platform": {"os": "linux", "architecture": "arm64"},
        "image": {"reference": image["name"], "descriptor": image["descriptor"]},
        "initProcess": {"executable": "/usr/bin/sleep", "arguments": ["infinity"], "terminal": False,
                        "workingDirectory": "/workspace", "environment": ["PATH=/usr/bin", "HOME=/home/sandbox"],
                        "user": {"raw": {"userString": "sandbox"}}},
        "mounts": [{"type": {"virtiofs": {}}, "options": [], "destination": "/workspace",
                    "source": (root / "source").read_text()}],
        "ssh": False, "publishedSockets": [], "publishedPorts": [], "readOnly": False,
        "readonlyPaths": [run[i + 1] for i, flag in enumerate(run) if flag == "--read-only-path"],
        "networks": [], "capAdd": ["CAP_NET_ADMIN"], "capDrop": [],
        "dns": {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []},
    }
    state = "running" if ["start", name] in calls else "stopped"
    instance = {"id": name, "configuration": config, "status": {"state": state, "networks": []}}
    scenario = os.environ.get("INSPECT") if launched else os.environ.get("BEFORE_EXEC")
    if scenario == "nic":
        config["networks"] = [{"network": "default"}]
    elif scenario == "running-nic" and state == "running":
        instance["status"]["networks"] = [{}]
    elif scenario == "wrong-token":
        config["labels"][key] = "not-ours"
    elif scenario == "no-label":
        config["labels"] = {}
    elif scenario == "persistent":
        config["labels"]["sbx.project"] = "other"
    elif scenario == "wrong-id":
        instance["id"] = "other"
    elif scenario == "wrong-config-id":
        config["id"] = "other"
    elif scenario == "duplicate-id":
        print('[{"id":"other",' + json.dumps(instance)[1:] + ']')
        sys.exit()
    elif scenario == "malformed":
        instance["configuration"] = None
    elif scenario == "deeply-nested":
        print("[" * (2 * sys.getrecursionlimit()))
        sys.exit()
    elif scenario == "unreadable":
        print("?")
        sys.exit()
    elif scenario == "other-missing":
        sys.exit("Error: container not found: other")
    elif scenario == "missing":
        sys.exit(f"Error: container not found: {name}")
    print(json.dumps([instance, instance] if scenario == "multiple" else [instance]))
    if scenario == "failed":
        sys.exit("inspection failed")
if arguments[0] == "delete":
    (Path.home() / ("network-" + arguments[-1])).unlink(missing_ok=True)
    if "DELETE" in os.environ:
        sys.exit("delete failed")
"""

IMAGE_STUB = """
if arguments[0] in ("image", "build"):
    sys.path.insert(0, tests)
    from workspace_runtime import Container
    result = Container()(["/fake/" + Path(sys.argv[0]).name, *arguments])
    if arguments[0] == "image" and arguments[1] in ("inspect", "list"):
        sys.stdout.buffer.write(result.stdout or b"")
    sys.stderr.buffer.write(result.stderr or b"")
    sys.exit(result.returncode)
"""

CONTAINER_STUB = """
if arguments[0] == "exec":
    assert (Path.home() / ("network-" + arguments[2])).exists()
    if "CRASH" in os.environ:
        os.kill(os.getpid(), signal.SIGKILL)
    if "TERMINATE" in os.environ:
        signal_launcher(signal.SIGTERM)
    print((root / "source").read_text())
    sys.exit(int(os.environ.get("GUEST_EXIT", "0")))
"""


TERMINAL_LOSS = """
import errno
import sys
import termios
from unittest.mock import patch

from sbx import main

error = termios.error(errno.ENOTTY, "Not a tty")
with (
    patch("sbx.workspace.launch.prepare_runtime"),
    patch("os.isatty", return_value=True),
    patch("termios.tcgetattr", side_effect=error if sys.argv[1] == "read" else None),
    patch("termios.tcsetattr", side_effect=error),
):
    sys.argv = ["sbx", "--ephemeral", "-w", "."]
    sys.exit(main())
"""


def install_launch_helpers(root):
    # git config --get returns 1 when no global name or email is set.
    git = root / "git"
    if not git.is_symlink():
        git.symlink_to("/usr/bin/false")
    helper = root / "sbx-network"
    helper.write_text(f"#!{sys.executable} -I\n" + NETWORK)
    helper.chmod(0o755)


def install_client(root, script):
    install_launch_helpers(root)
    executable = root / "container"
    header = f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n"
    executable.write_text(header + CONTAINER_SETUP + script + IMAGE_STUB)
    executable.chmod(0o755)
    builder = root / "sbx-builder"
    if not builder.is_symlink():
        builder.symlink_to(executable)


class SandboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        self.root = base / "cwd"
        self.root.mkdir()
        self.workspace = self.root / "project's files $HOME"
        self.workspace.mkdir()
        self.running = json.dumps({"status": "running", "paths": {"appRoot": str(self.root)}})

    def install_container(self):
        install_client(self.root, CONTAINER_STUB)

    def calls(self):
        log = self.root / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def launch_actions(self, calls):
        inventory = ["list", "--all", "--format", "json"]
        previous = 0
        for index, call in enumerate(calls):
            if call[0] in ("create", "start"):
                self.assertIn(inventory, calls[previous:index], f"missing inventory before {call[0]}")
                previous = index + 1
        return [call for call in calls if call[0] not in ("image", "build") and call != inventory]

    def get_actions_after_status(self):
        calls = self.calls()
        self.assertEqual(calls[:1], [SYSTEM_STATUS])
        return [call for call in calls[1:] if call != SYSTEM_STATUS]

    def launch(self, *arguments, **environment):
        (self.root / "calls").unlink(missing_ok=True)
        return subprocess.run(
            [shutil.which("sbx"), *arguments],
            cwd=self.root,
            env={
                "HOME": str(self.home),
                "PATH": str(self.root),
                "TEST_PID": str(os.getpid()),
                "STATUS_JSON": self.running,
                "STATUS_CODE": "0",
                **environment,
            },
            capture_output=True,
            text=True,
            timeout=5,
        )

    def assert_sandbox_run(self, run):
        self.assertEqual(run[0], "create")
        # Extra options can share host data or override the isolated network.
        flags, command = getopt.getopt(run[1:], "", [
            "init", "name=", "label=", "platform=", "mount=", "workdir=", "user=", "entrypoint=",
            "network=", "dns=", "cap-add=", "read-only-path=",
        ])
        self.assertRegex(command[0], r"^sbx/ubuntu:[a-f0-9]{32}$")
        self.assertEqual(command[1:], ["infinity"])
        options = dict(flags)
        self.assertEqual(len(options), len(flags), flags)
        self.assertEqual(options["--entrypoint"], "/usr/bin/sleep")
        self.assertEqual(options["--user"], "sandbox")
        self.assertEqual(options["--network"], "none")
        self.assertEqual(options["--dns"], "192.168.127.1")
        self.assertEqual(options["--cap-add"], "NET_ADMIN")
        self.assertEqual(options.get("--read-only-path"), "/workspace/.sbx")
        self.assertIn("--init", options)
        self.assertIn("--mount", options)
        self.assertEqual(options.get("--platform"), "linux/arm64")
        self.assertEqual(options.get("--workdir"), "/workspace")
        return options

    def test_stopped_service_attempts_noninteractive_setup_and_stops_on_failure(self):
        self.install_container()
        result = self.launch("-w", ".", STATUS_JSON='{"status":"unregistered"}', STATUS_CODE="1", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [SYSTEM_START])

    def test_stopped_service_starts_before_running(self):
        self.install_container()
        result = self.launch(
            "--ephemeral", "-w", self.workspace, STATUS_JSON='{"status":"not running"}', STATUS_CODE="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        start, *calls = self.get_actions_after_status()
        self.assertEqual(start, SYSTEM_START)
        self.assert_ephemeral_cleanup(calls)

    def test_kernel_install_failure_prevents_launch(self):
        self.install_container()
        result = self.launch("-w", ".", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_ephemeral_directory_installs_missing_kernel_and_runs_disposable_bash(self):
        self.install_container()
        result = self.launch("-w", ".", "--ephemeral")
        self.assertEqual(result.returncode, 0, result.stderr)
        install, *calls = self.get_actions_after_status()
        self.assertEqual(install, INSTALL_KERNEL)
        self.assert_ephemeral_cleanup(calls)

    def test_default_ubuntu_ignores_parent_and_environment_settings(self):
        self.install_container()
        config = self.root / ".sbx/config.yaml"
        config.parent.mkdir(mode=0o700)
        config.write_text("default_image: codex")
        config.chmod(0o600)
        result = self.launch("--ephemeral", "-w", self.workspace, SBX_DEFAULT_IMAGE="claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_ephemeral_cleanup(self.get_actions_after_status()[1:])

    def test_disposable_refuses_missing_or_broken_gateway_without_a_fallback(self):
        self.install_container()
        (self.root / "sbx-network").unlink()
        result = self.launch("--ephemeral", "-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sbx-network", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])
        self.install_container()
        result = self.launch("--ephemeral", "-w", ".", NETWORK_REPLY="NO\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("network", result.stderr)
        _, create, *actions = self.launch_actions(self.get_actions_after_status())
        name = self.assert_sandbox_run(create)["--name"]
        actions = self.after_inspections(actions, name)
        self.assertEqual(actions[:2], [["start", name], ["inspect", name]])
        self.assert_owned_deletion(actions[2:], name)

    def test_disposable_rejects_nic_before_network_setup(self):
        self.install_container()
        for phase in ("nic", "running-nic"):
            with self.subTest(phase=phase):
                result = self.launch("--ephemeral", "-w", ".", BEFORE_EXEC=phase)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("network", result.stderr)
                helpers = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
                self.assertEqual(self.launch_actions(helpers), [])
                self.assertFalse(any(args[0] in ("run", "exec") for args in self.calls()))

    def test_unsafe_private_root_is_not_reported_as_bad_yaml(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir()
        private.chmod(0o770)
        result = self.launch("--ephemeral", "-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertIn("writable", result.stderr)
        self.assertNotIn("syntax", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_fifo_in_place_of_config_does_not_block_or_start_container(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir(mode=0o700)
        os.mkfifo(private / "config.yaml", mode=0o600)
        result = self.launch("--ephemeral", "-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config.yaml", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_unusable_status_does_not_start_or_run(self):
        self.install_container()
        for status, code in [
            ("unavailable", "1"),
            ('{"status":"failed"}', "1"),
            ('{"status":"running"}', "0"),
            ('{"status":"running","paths":{"appRoot":""}}', "0"),
        ]:
            with self.subTest(status=status):
                result = self.launch("-w", ".", STATUS_JSON=status, STATUS_CODE=code)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("system status", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.get_actions_after_status(), [])

    def test_rejects_non_directories_before_accessing_container(self):
        self.install_container()
        (self.root / "file").touch()
        for path in ["", "missing", "file", "codex"]:
            with self.subTest(path=path):
                result = self.launch("-w", path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.calls(), [])
                self.assertFalse((self.home / ".sbx").exists())

    def assert_private_rejection(self, directory):
        result = self.launch("-w", directory)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_rejects_private_ancestors_before_first_use(self):
        self.install_container()
        alias = self.root / "home-link"
        alias.symlink_to(self.home)
        for directory in (self.home, self.home.parent, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)
                self.assertFalse((self.home / ".sbx").exists())

    def test_rejects_private_tree_and_aliases(self):
        self.install_container()
        private = self.home / ".sbx"
        nested = private / "images" / "local"
        nested.mkdir(parents=True)
        alias = self.root / "private-link"
        alias.symlink_to(nested)
        for directory in (self.home, private, nested, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)

    def test_private_tree_distinguishes_siblings_from_filesystem_aliases(self):
        self.install_container()
        private = self.home / ".sbx"
        private.mkdir(mode=0o755)
        for name in (".sbx-examples", ".SBX"):
            with self.subTest(name=name):
                sibling = self.home / name
                sibling.mkdir(exist_ok=True)
                if sibling.samefile(private):
                    self.assert_private_rejection(sibling)
                else:
                    result = self.launch("--ephemeral", "-w", sibling, GUEST_EXIT="37")
                    self.assertEqual(result.returncode, 37, result.stderr)
                    self.assert_workspace_mount(result, self.get_actions_after_status()[1:], sibling)

    def test_rejects_dangling_and_live_private_root_links(self):
        self.install_container()
        target = self.root / "other"
        (self.home / ".sbx").symlink_to(target)
        with self.subTest("dangling"):
            self.assert_private_rejection(self.workspace)
        target.mkdir()
        with self.subTest("live"):
            self.assert_private_rejection(self.workspace)

    def test_rejects_replaced_workspace_after_setup(self):
        self.install_container()
        result = self.launch("-w", self.workspace, REPLACE_WORKSPACE=str(self.workspace))
        self.assertFalse(self.workspace.samefile(self.root / "original"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("directory", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_rechecks_private_root_after_setup(self):
        self.install_container()
        result = self.launch("-w", self.workspace, LINK_PRIVATE_ROOT=str(self.workspace))
        self.assertTrue((self.home / ".sbx").samefile(self.workspace))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sbx", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_runs_only_selected_directory_without_replacing_existing_kernel(self):
        self.install_container()
        kernels = self.root / "kernels"
        kernels.mkdir()
        (kernels / "custom").touch()
        (kernels / "default.kernel-arm64").symlink_to(kernels / "custom")
        directory = self.workspace / "name:other,readonly=1"
        directory.mkdir()
        (self.root / "link").symlink_to(directory)
        (self.root / "codex").symlink_to(directory)
        (self.root / "--ephemeral").symlink_to(directory)
        (self.root / "-e").symlink_to(directory)
        for arguments in [
            ("--ephemeral", "-w", "link"), ("-e", "--workspace", "codex"),
            ("--ephemeral", "--workspace=--ephemeral"), ("-e", "--workspace=-e"),
        ]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments, CONTAINER_DEFAULT_PLATFORM="linux/amd64", GUEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)
                self.assert_workspace_mount(result, self.get_actions_after_status(), directory)

    def assert_workspace_mount(self, result, calls, directory):
        self.assert_ephemeral_cleanup(calls)
        options = self.assert_sandbox_run(self.launch_actions(calls)[0])
        fields = options["--mount"].split(",")
        mount = dict(field.split("=", 1) for field in fields)
        self.assertEqual(len(mount), len(fields), fields)
        source = Path(result.stdout.strip()) / mount.pop("source")
        self.assertEqual(source.resolve(), directory)
        self.assertEqual(mount, {"type": "bind", "target": "/workspace"})

    def test_interrupt_before_launch_exits_without_deleting_anything(self):
        self.install_container()
        result = self.launch("-w", ".", INTERRUPT_SETUP="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [SYSTEM_STATUS])

    def after_inspections(self, actions, name):
        expected = ["inspect", name]
        self.assertEqual(actions[0], expected)
        while actions and actions[0] == expected:
            actions = actions[1:]
        return actions

    def assert_ephemeral_launch(self, calls):
        run, *actions = self.launch_actions(calls)
        options = self.assert_sandbox_run(run)
        name = options.get("--name")
        self.assertTrue(name)
        self.assertIn("--label", options)
        key, token = options["--label"].split("=", 1)
        self.assertTrue(key and token)
        self.assertNotIn(token, name)
        actions = self.after_inspections(actions, name)
        self.assertEqual(actions[0], ["start", name])
        actions = self.after_inspections(actions[1:], name)
        probe, *actions = actions
        self.assertEqual(probe[:5], ["exec", name, "/usr/bin/setpriv", "--no-new-privs", "--"])
        self.assertEqual(probe[-1], "/proc/self/mountinfo")
        self.assertEqual(actions[0], ["exec", "-it", name, "/usr/bin/setpriv", "--no-new-privs", "--", "/bin/bash"])
        helpers = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
        self.assertEqual(helpers[-1], ["network", str(self.root / "container"), name])
        return name, token, actions[1:]

    def assert_owned_deletion(self, cleanup, name):
        self.assertEqual(cleanup[:2], [["inspect", name], ["delete", "--force", name]])
        for call in cleanup[2:]:
            self.assertEqual(call, ["inspect", name])

    def assert_ephemeral_cleanup(self, calls):
        name, token, cleanup = self.assert_ephemeral_launch(calls)
        self.assert_owned_deletion(cleanup, name)
        return name, token

    def test_termination_cleans_up_only_the_affected_vm(self):
        self.install_container()
        names = set()
        tokens = set()
        for event, code in [("CRASH", 137), ("CRASH", 137), ("TERMINATE", 143)]:
            result = self.launch("--ephemeral", "-w", ".", **{event: "1"})
            self.assertEqual(result.returncode, code)
            self.assertEqual(result.stderr, "")
            install, *calls = self.get_actions_after_status()
            self.assertEqual(install, INSTALL_KERNEL)
            name, token = self.assert_ephemeral_cleanup(calls)
            names.add(name)
            tokens.add(token)
        self.assertEqual(len(names), 3)
        self.assertEqual(len(tokens), 3)

    def crash(self, **environment):
        result = self.launch("--ephemeral", "-w", ".", CRASH="1", **environment)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        install, *calls = self.get_actions_after_status()
        self.assertEqual(install, INSTALL_KERNEL)
        name, _, cleanup = self.assert_ephemeral_launch(calls)
        return name, cleanup, result.stderr

    def test_unverified_container_is_never_deleted(self):
        self.install_container()
        for scenario in (
            "wrong-token", "no-label", "persistent", "wrong-id", "wrong-config-id", "malformed",
            "unreadable", "deeply-nested", "other-missing", "multiple", "duplicate-id", "failed",
        ):
            with self.subTest(scenario=scenario):
                name, cleanup, error = self.crash(INSPECT=scenario)
                self.assertEqual(cleanup, [["inspect", name]])
                self.assertIn("cleanup", error)
                self.assertIn(name, error)

    def test_removed_container_needs_no_cleanup_warning(self):
        self.install_container()
        name, cleanup, error = self.crash(INSPECT="missing")
        self.assertEqual(cleanup, [["inspect", name]])
        self.assertEqual(error, "")
        name, cleanup, error = self.crash(DELETE="race")
        self.assertEqual(cleanup, [["inspect", name], ["delete", "--force", name], ["inspect", name]])
        self.assertEqual(error, "")

    def test_failed_cleanup_reports_the_surviving_container_without_retry(self):
        self.install_container()
        name, cleanup, error = self.crash(DELETE="failed")
        self.assertEqual(cleanup, [["inspect", name], ["delete", "--force", name], ["inspect", name]])
        self.assertIn("cleanup", error)
        self.assertIn(name, error)

    def test_unavailable_cleanup_client_does_not_mask_the_signal(self):
        for action in ("exec", "inspect"):
            with self.subTest(action=action):
                self.install_container()
                name, cleanup, error = self.crash(DISAPPEAR_AFTER=action)
                self.assertEqual(cleanup, [] if action == "exec" else [["inspect", name]])
                self.assertIn("cleanup", error)
                self.assertIn(name, error)

    def launch_with_terminal_loss(self, operation, stderr=subprocess.PIPE, **environment):
        self.install_container()
        (self.root / "calls").unlink(missing_ok=True)
        return subprocess.run(
            [sys.executable, "-I", "-c", TERMINAL_LOSS, operation],
            cwd=self.root, env={"HOME": str(self.home), "PATH": str(self.root), "CRASH": "1", **environment},
            stderr=stderr, text=True, timeout=5,
        )

    def test_terminal_loss_before_launch(self):
        result = self.launch_with_terminal_loss("read")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("read terminal", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_terminal_loss_during_restore(self):
        reader, disconnected = os.pipe()
        self.addCleanup(os.close, disconnected)
        os.close(reader)
        for stderr in (subprocess.PIPE, disconnected):
            result = self.launch_with_terminal_loss("restore", stderr)
            self.assertEqual(result.returncode, 137, result.stderr)
            if stderr == subprocess.PIPE:
                self.assertIn("restore terminal", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
            self.assert_ephemeral_cleanup(self.calls())

        result = self.launch_with_terminal_loss("restore", disconnected, DISAPPEAR_AFTER="inspect")
        self.assertEqual(result.returncode, 137)
        name, _, cleanup = self.assert_ephemeral_launch(self.calls())
        self.assertEqual(cleanup, [["inspect", name]])

    def test_broken_container_reports_launch_error(self):
        (self.root / "sbx-builder").symlink_to("/usr/bin/true")
        executable = self.root / "container"
        executable.write_text("#!/nonexistent/interpreter\n")
        executable.chmod(0o755)
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_container_reports_install_guidance(self):
        result = self.launch("-w", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertIn("install", result.stderr.lower())
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.home / ".sbx").exists())

    def test_ephemeral_without_a_directory_mounts_the_current_directory(self):
        self.install_container()
        result = self.launch("--ephemeral")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_workspace_mount(result, self.get_actions_after_status()[1:], self.root)

    def test_management_verbs_as_directories_require_the_workspace_option(self):
        self.install_container()
        for verb in ("ls", "shell", "stop", "rm", "images", "profiles", "build"):
            (self.root / verb).mkdir()
            for args in [(verb, "--ephemeral"), ("--ephemeral", verb)]:
                with self.subTest(args=args):
                    self.assertNotEqual(self.launch(*args).returncode, 0)
                    self.assertEqual(self.calls(), [])
        result = self.launch("shell")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reserved", result.stderr)
        self.assertEqual(self.calls(), [])
        for args in [("--ephemeral", "-w", "./ls"), ("--ephemeral", "--workspace", "ls")]:
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_workspace_mount(result, self.get_actions_after_status()[1:], self.root / "ls")

    def test_version_without_container_or_valid_config(self):
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        version = tomllib.loads(project.read_text())["project"]["version"]
        (self.home / ".sbx").mkdir()
        (self.home / ".sbx/config.yaml").write_text("[")
        for flag in ("--version", "-v"):
            with self.subTest(flag=flag):
                result = self.launch(flag)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, f"sbx {version}\n")
                self.assertEqual(result.stderr, "")

    def test_help_groups_commands_and_lists_both_ephemeral_flags(self):
        result = self.launch("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        options, heading, commands = result.stdout.partition("Commands:")
        self.assertTrue(heading, result.stdout)
        self.assertIn("-e", options.replace(",", " ").split())
        self.assertIn("--ephemeral", options)
        self.assertIn("-v", options.replace(",", " ").split())
        self.assertIn("--version", options)
        usage = "sbx [OPTIONS] [IMAGE] [-- ARGS...]"
        self.assertIn(usage, options)
        for image in ("ubuntu", "claude", "codex", "pi"):
            self.assertIn(image, options.replace(",", " ").split())
        with_image = self.launch("claude", "--help")
        self.assertEqual(with_image.returncode, 0, with_image.stderr)
        self.assertIn(usage, with_image.stdout)
        self.assertIn("-w", options.replace(",", " ").split())
        self.assertIn("--workspace DIRECTORY", options)
        self.assertIn("current directory", options)
        self.assertNotIn("IMAGE DIRECTORY", result.stdout)
        self.assertIn(".sbx/Containerfile", options)
        self.assertIn("automatically", options)
        for command in ("images", "build [IMAGE]", "ls", "stop ID", "stop ID --force", "rm ID"):
            self.assertIn(f"sbx {command}", commands)

    def test_repeated_ephemeral_flags_are_rejected_before_accessing_container(self):
        self.install_container()
        for first in ("-e", "--ephemeral"):
            for second in ("-e", "--ephemeral"):
                with self.subTest(first=first, second=second):
                    result = self.launch(first, "-w", ".", second)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("only once", result.stderr)
                    self.assertEqual(self.calls(), [])

    def test_rejects_extra_positionals_before_accessing_container(self):
        self.install_container()
        for arguments in [("-e", "ubuntu", "."), ("ubuntu", "-e", self.workspace)]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertRegex(result.stderr, r"(?<!-)-w\b")
                self.assertIn("--workspace", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_rejects_positional_paths_before_accessing_container(self):
        self.install_container()
        (self.root / "claude").mkdir()
        for path in (".", "..", "./claude", self.workspace):
            with self.subTest(path=path):
                result = self.launch(path)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertRegex(result.stderr, r"(?<!-)-w\b")
                self.assertIn("--workspace", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_separator_passes_arguments_to_the_default_disposable_command(self):
        self.install_container()
        (self.root / "ls").mkdir()
        for arguments in [(), ("ubuntu",), ("-e",), ("ls",), ("--version",), ("-v",)]:
            with self.subTest(arguments=arguments):
                result = self.launch("-e", "--", *arguments, GUEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)
                self.assertEqual(Path(result.stdout.strip()), self.root)
                probe, command = [call for call in self.calls() if call[0] == "exec"]
                self.assertEqual(probe[-1], "/proc/self/mountinfo")
                self.assertEqual(command[command.index("--") + 1:], ["/bin/bash", *arguments])

    def test_misplaced_guest_arguments_suggest_the_separator_without_echoing_prompts(self):
        self.install_container()
        for arguments in [("-p", "private-prompt"), ("--prompt=private-prompt",), ("private-prompt",)]:
            with self.subTest(arguments=arguments):
                result = self.launch("claude", *arguments)
                self.assertEqual(result.returncode, 2, result.stderr)
                detail = result.stderr.splitlines()[-1]
                self.assertIn("--", detail.split())
                self.assertIn("guest", detail)
                self.assertNotIn("private-prompt", result.stdout + result.stderr)
                self.assertEqual(self.calls(), [])

    def test_invalid_launch_prefix_never_consumes_or_discloses_guest_arguments(self):
        self.install_container()
        for prefix in [("-w",), ("-r", "80"), ("./bad",), ("claude", "."), ("claude", "-p")]:
            with self.subTest(prefix=prefix):
                result = self.launch(*prefix, "--", "private-prompt", "--help")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("private-prompt", result.stdout + result.stderr)
                self.assertEqual(self.calls(), [])

    def test_rejects_invalid_launch_arguments_before_accessing_container(self):
        self.install_container()
        for arguments, detail in [
            ((".", "."), "directory"), (("--ephemeral", ".", "."), "directory"),
            (("--ephem", "-w", "."), "--ephem"), (("-w", ".", "--ephemeral=no"), "--ephemeral"),
            (("-w",), "-w"), (("ubuntu", "--workspace"), "--workspace"),
        ]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertEqual(self.calls(), [])
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage: sbx", result.stderr)
                self.assertIn(detail, result.stderr)
