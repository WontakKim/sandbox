import getopt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SYSTEM_STATUS = ["system", "status", "--format", "json"]
SYSTEM_START = ["system", "start", "--enable-kernel-install"]
INSTALL_KERNEL = ["system", "kernel", "set", "--recommended"]


CONTAINER_STUB = """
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
        private = Path.home() / ".sandbox"
        if private.exists():
            private.rename(root / "original-private")
        private.symlink_to(os.environ["LINK_PRIVATE_ROOT"])
if arguments[0] == os.environ.get("DISAPPEAR_AFTER"):
    Path(__file__).unlink()
if arguments[0] == "inspect":
    calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
    run = next(call for call in calls if call[0] == "run")
    name = run[run.index("--name") + 1]
    key, token = run[run.index("--label") + 1].split("=", 1)
    config = {"id": name, "labels": {key: token}}
    instance = {"id": name, "configuration": config, "status": {"state": "running"}}
    scenario = os.environ.get("INSPECT")
    if scenario == "wrong-token":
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
    elif scenario == "missing" or (os.environ.get("DELETE") == "race" and ["delete", "--force", name] in calls):
        sys.exit(f"Error: container not found: {name}")
    print(json.dumps([instance, instance] if scenario == "multiple" else [instance]))
    if scenario == "failed":
        sys.exit("inspection failed")
if arguments[0] == "delete" and "DELETE" in os.environ:
    sys.exit("delete failed")
if arguments[0] == "run":
    if "CRASH" in os.environ:
        os.kill(os.getpid(), signal.SIGKILL)
    if "TERMINATE" in os.environ:
        signal_launcher(signal.SIGTERM)
    print(os.getcwd())
    sys.exit(int(os.environ.get("GUEST_EXIT", "0")))
"""


TERMINAL_LOSS = """
import errno
from pathlib import Path
import sys
import termios
from unittest.mock import patch

from sbx import run_shell

error = termios.error(errno.ENOTTY, "Not a tty")
with (
    patch("os.isatty", return_value=True),
    patch("termios.tcgetattr", side_effect=error if sys.argv[1] == "read" else None),
    patch("termios.tcsetattr", side_effect=error),
):
    sys.exit(run_shell(Path.cwd() / "container", Path.cwd()))
"""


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
        executable = self.root / "container"
        executable.write_text(f"#!{sys.executable} -I\n" + CONTAINER_STUB)
        executable.chmod(0o755)

    def calls(self):
        log = self.root / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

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
        self.assertEqual(run[0], "run")
        # Extra options can share host data or override Container's network and resource defaults.
        try:
            flags, command = getopt.getopt(
                run[1:], "itw:", ["interactive", "tty", "rm", "name=", "label=", "platform=", "mount=", "workdir="]
            )
        except getopt.GetoptError as error:
            self.fail(str(error))
        self.assertEqual(command, ["ubuntu:24.04", "/bin/bash"])
        aliases = {"-i": "--interactive", "-t": "--tty", "-w": "--workdir"}
        options = {aliases.get(flag, flag): value for flag, value in flags}
        self.assertEqual(len(options), len(flags), flags)
        self.assertIn("--interactive", options)
        self.assertIn("--tty", options)
        self.assertIn("--rm", options)
        self.assertIn("--mount", options)
        self.assertEqual(options.get("--platform"), "linux/arm64")
        self.assertEqual(options.get("--workdir"), "/workspace")
        return options

    def test_stopped_service_attempts_noninteractive_setup_and_stops_on_failure(self):
        self.install_container()
        result = self.launch(".", STATUS_JSON='{"status":"unregistered"}', STATUS_CODE="1", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [SYSTEM_START])

    def test_stopped_service_starts_before_running(self):
        self.install_container()
        result = self.launch("--ephemeral", self.workspace, STATUS_JSON='{"status":"not running"}', STATUS_CODE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        start, run = self.get_actions_after_status()
        self.assertEqual(start, SYSTEM_START)
        self.assert_sandbox_run(run)

    def test_kernel_install_failure_prevents_launch(self):
        self.install_container()
        result = self.launch(".", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_ephemeral_directory_installs_missing_kernel_and_runs_disposable_bash(self):
        self.install_container()
        result = self.launch(".", "--ephemeral")
        self.assertEqual(result.returncode, 0, result.stderr)
        install, run = self.get_actions_after_status()
        self.assertEqual(install, INSTALL_KERNEL)
        self.assert_sandbox_run(run)

    def test_clearing_trust_without_an_image_runs_stock_and_ignores_project_and_environment(self):
        self.install_container()
        (self.root / ".sandbox").mkdir()
        (self.root / ".sandbox/config.toml").write_text('default_image = "codex"')
        for profile in (None, "missing"):
            if profile:
                config = self.home / ".sandbox/config.toml"
                config.parent.mkdir(mode=0o700, exist_ok=True)
                config.write_text(f'default_profile = "{profile}"')
                config.chmod(0o600)
            result = self.launch("--ephemeral", ".", "--no-profile", SBX_DEFAULT_IMAGE="claude")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_sandbox_run(self.get_actions_after_status()[-1])

    def test_unsafe_private_root_is_not_reported_as_bad_toml(self):
        self.install_container()
        private = self.home / ".sandbox"
        private.mkdir()
        private.chmod(0o770)
        result = self.launch("--ephemeral", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sandbox", result.stderr)
        self.assertIn("writable", result.stderr)
        self.assertNotIn("syntax", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_fifo_in_place_of_config_does_not_block_or_start_container(self):
        self.install_container()
        private = self.home / ".sandbox"
        private.mkdir(mode=0o700)
        os.mkfifo(private / "config.toml", mode=0o600)
        result = self.launch("--ephemeral", ".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("config.toml", result.stderr)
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
                result = self.launch(".", STATUS_JSON=status, STATUS_CODE=code)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("system status", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.get_actions_after_status(), [])

    def test_rejects_non_directories_before_accessing_container(self):
        self.install_container()
        (self.root / "file").touch()
        for path in ["", "missing", "file"]:
            with self.subTest(path=path):
                result = self.launch(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.calls(), [])
                self.assertFalse((self.home / ".sandbox").exists())

    def assert_private_rejection(self, directory):
        result = self.launch(directory)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sandbox", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_rejects_private_ancestors_before_first_use(self):
        self.install_container()
        alias = self.root / "home-link"
        alias.symlink_to(self.home)
        for directory in (self.home, self.home.parent, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)
                self.assertFalse((self.home / ".sandbox").exists())

    def test_rejects_private_tree_and_aliases(self):
        self.install_container()
        private = self.home / ".sandbox"
        nested = private / "profiles" / "company"
        nested.mkdir(parents=True)
        alias = self.root / "profile-link"
        alias.symlink_to(nested)
        for directory in (self.home, private, nested, alias):
            with self.subTest(directory=directory):
                self.assert_private_rejection(directory)

    def test_private_tree_distinguishes_siblings_from_filesystem_aliases(self):
        self.install_container()
        private = self.home / ".sandbox"
        private.mkdir(mode=0o755)
        for name in (".sandbox-examples", ".SANDBOX"):
            with self.subTest(name=name):
                sibling = self.home / name
                sibling.mkdir(exist_ok=True)
                if sibling.samefile(private):
                    self.assert_private_rejection(sibling)
                else:
                    result = self.launch("--ephemeral", sibling, GUEST_EXIT="37")
                    self.assertEqual(result.returncode, 37, result.stderr)
                    self.assert_workspace_mount(result, self.get_actions_after_status()[-1], sibling)

    def test_rejects_dangling_and_live_private_root_links(self):
        self.install_container()
        target = self.root / "other"
        (self.home / ".sandbox").symlink_to(target)
        with self.subTest("dangling"):
            self.assert_private_rejection(self.workspace)
        target.mkdir()
        with self.subTest("live"):
            self.assert_private_rejection(self.workspace)

    def test_rejects_replaced_workspace_after_setup(self):
        self.install_container()
        result = self.launch(self.workspace, REPLACE_WORKSPACE=str(self.workspace))
        self.assertFalse(self.workspace.samefile(self.root / "original"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("directory", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.get_actions_after_status(), [INSTALL_KERNEL])

    def test_rechecks_private_root_after_setup(self):
        self.install_container()
        result = self.launch(self.workspace, LINK_PRIVATE_ROOT=str(self.workspace))
        self.assertTrue((self.home / ".sandbox").samefile(self.workspace))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(".sandbox", result.stderr)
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
        (self.root / "--ephemeral").symlink_to(directory)
        for arguments in [("--ephemeral", "link"), ("--ephemeral", "--", "--ephemeral")]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments, CONTAINER_DEFAULT_PLATFORM="linux/amd64", GUEST_EXIT="37")
                self.assertEqual(result.returncode, 37, result.stderr)
                (run,) = self.get_actions_after_status()
                self.assert_workspace_mount(result, run, directory)

    def assert_workspace_mount(self, result, run, directory):
        options = self.assert_sandbox_run(run)
        fields = options["--mount"].split(",")
        mount = dict(field.split("=", 1) for field in fields)
        self.assertEqual(len(mount), len(fields), fields)
        source = Path(result.stdout.strip()) / mount.pop("source")
        self.assertEqual(source.resolve(), directory)
        self.assertEqual(mount, {"type": "bind", "target": "/workspace"})

    def test_interrupt_before_launch_exits_without_deleting_anything(self):
        self.install_container()
        result = self.launch(".", INTERRUPT_SETUP="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [SYSTEM_STATUS])

    def assert_session_cleanup(self, calls):
        run, *cleanup = calls
        options = self.assert_sandbox_run(run)
        name = options.get("--name")
        self.assertTrue(name)
        self.assertIn("--label", options)
        key, token = options["--label"].split("=", 1)
        self.assertTrue(key and token)
        self.assertNotIn(token, name)
        self.assertEqual(cleanup, [["inspect", name], ["delete", "--force", name]])
        return name, token

    def test_termination_cleans_up_only_the_affected_session(self):
        self.install_container()
        names = set()
        tokens = set()
        for event, code in [("CRASH", 137), ("CRASH", 137), ("TERMINATE", 143)]:
            result = self.launch("--ephemeral", ".", **{event: "1"})
            self.assertEqual(result.returncode, code)
            self.assertEqual(result.stderr, "")
            install, *calls = self.get_actions_after_status()
            self.assertEqual(install, INSTALL_KERNEL)
            name, token = self.assert_session_cleanup(calls)
            names.add(name)
            tokens.add(token)
        self.assertEqual(len(names), 3)
        self.assertEqual(len(tokens), 3)

    def crash(self, **environment):
        result = self.launch("--ephemeral", ".", CRASH="1", **environment)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        install, run, *cleanup = self.get_actions_after_status()
        self.assertEqual(install, INSTALL_KERNEL)
        return self.assert_sandbox_run(run)["--name"], cleanup, result.stderr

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
        for action in ("run", "inspect"):
            with self.subTest(action=action):
                self.install_container()
                name, cleanup, error = self.crash(DISAPPEAR_AFTER=action)
                self.assertEqual(cleanup, [] if action == "run" else [["inspect", name]])
                self.assertIn("cleanup", error)
                self.assertIn(name, error)

    def launch_with_terminal_loss(self, operation, stderr=subprocess.PIPE, **environment):
        self.install_container()
        (self.root / "calls").unlink(missing_ok=True)
        return subprocess.run(
            [sys.executable, "-I", "-c", TERMINAL_LOSS, operation],
            cwd=self.root, env={"HOME": str(self.home), "CRASH": "1", **environment},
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
            self.assert_session_cleanup(self.calls())

        result = self.launch_with_terminal_loss("restore", disconnected, DISAPPEAR_AFTER="inspect")
        self.assertEqual(result.returncode, 137)
        run, inspect = self.calls()
        self.assertEqual(inspect, ["inspect", self.assert_sandbox_run(run)["--name"]])

    def test_broken_container_reports_launch_error(self):
        executable = self.root / "container"
        executable.write_text("#!/nonexistent/interpreter\n")
        executable.chmod(0o755)
        result = self.launch(".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_container_reports_install_guidance(self):
        result = self.launch(".")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("container", result.stderr)
        self.assertIn("install", result.stderr.lower())
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((self.home / ".sandbox").exists())

    def test_management_verbs_as_directories_require_an_escape(self):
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
        for args in [("--ephemeral", "./ls"), ("--ephemeral", "--", "ls")]:
            with self.subTest(args=args):
                result = self.launch(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_workspace_mount(result, self.calls()[-1], self.root / "ls")

    def test_rejects_invalid_launch_arguments_before_accessing_container(self):
        self.install_container()
        for arguments in [
            (), (".", "."), ("--ephemeral",), ("--ephemeral", ".", "."),
            ("--ephem", "."), (".", "--ephemeral=no"),
        ]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertEqual(self.calls(), [])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("usage: sbx", result.stderr)
                self.assertIn("directory", result.stderr)
