import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CONTAINER_STUB = """
import json
import os
import signal
import sys

def signal_launcher(signum):
    parent = os.getppid()
    if parent > 1 and parent != int(os.environ["TEST_PID"]):
        os.kill(parent, signum)

arguments = sys.argv[1:]
with open(os.path.join(os.path.dirname(__file__), "calls"), "a") as log:
    print(json.dumps(arguments), file=log)
if arguments == ["system", "status", "--format", "json"]:
    if "INTERRUPT_SETUP" in os.environ:
        signal_launcher(signal.SIGINT)
    print(os.environ["STATUS_JSON"])
    sys.exit(int(os.environ["STATUS_CODE"]))
if arguments[:2] in (["system", "start"], ["system", "kernel"]) and "FAIL_SETUP" in os.environ:
    sys.exit("kernel download failed")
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
        self.root = Path(temporary.name).resolve()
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

    def launch(self, *arguments, **environment):
        return subprocess.run(
            [shutil.which("sbx"), *arguments],
            cwd=self.root,
            env={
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

    def test_stopped_service_attempts_noninteractive_setup_and_stops_on_failure(self):
        self.install_container()
        result = self.launch(".", STATUS_JSON='{"status":"unregistered"}', STATUS_CODE="1", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls()[-1], ["system", "start", "--enable-kernel-install"])

    def test_stopped_service_starts_before_running(self):
        self.install_container()
        result = self.launch(self.workspace, STATUS_JSON='{"status":"not running"}', STATUS_CODE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, start, run = self.calls()
        self.assertEqual(start, ["system", "start", "--enable-kernel-install"])
        self.assertEqual(run[0], "run")

    def test_kernel_install_failure_prevents_launch(self):
        self.install_container()
        result = self.launch(".", FAIL_SETUP="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kernel download failed", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls()[-1], ["system", "kernel", "set", "--recommended"])

    def test_running_service_without_kernel_gets_recommended_kernel(self):
        self.install_container()
        result = self.launch(".")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, install, run = self.calls()
        self.assertEqual(install, ["system", "kernel", "set", "--recommended"])
        self.assertEqual(run[0], "run")

    def test_unusable_status_does_not_start_or_run(self):
        self.install_container()
        for status, code in [
            ("unavailable", "1"),
            ('{"status":"failed"}', "1"),
            ('{"status":"running"}', "0"),
            ('{"status":"running","paths":{"appRoot":""}}', "0"),
        ]:
            with self.subTest(status=status):
                (self.root / "calls").unlink(missing_ok=True)
                result = self.launch(".", STATUS_JSON=status, STATUS_CODE=code)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("system status", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.calls(), [["system", "status", "--format", "json"]])

    def test_rejects_non_directories_before_accessing_container(self):
        (self.root / "file").touch()
        for path in ["", "missing", "file"]:
            with self.subTest(path=path):
                result = self.launch(path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("directory", result.stderr)
                self.assertNotIn("Traceback", result.stderr)

    def test_runs_only_selected_directory_without_replacing_existing_kernel(self):
        self.install_container()
        kernels = self.root / "kernels"
        kernels.mkdir()
        (kernels / "custom").touch()
        (kernels / "default.kernel-arm64").symlink_to(kernels / "custom")
        directory = self.workspace / "name:other,readonly=1"
        directory.mkdir()
        (self.root / "link").symlink_to(directory)
        result = self.launch("link", CONTAINER_DEFAULT_PLATFORM="linux/amd64", GUEST_EXIT="37")
        self.assertEqual(result.returncode, 37, result.stderr)
        status, run = self.calls()
        self.assertEqual(status, ["system", "status", "--format", "json"])
        self.assertEqual(run[0], "run")
        self.assertEqual(run[-2:], ["ubuntu:24.04", "/bin/bash"])
        self.assertIn("--interactive", run)
        self.assertIn("--tty", run)
        self.assertIn("--rm", run)
        self.assertEqual(run[run.index("--platform") + 1], "linux/arm64")
        self.assertEqual(run[run.index("--workdir") + 1], "/workspace")
        self.assertEqual(run.count("--mount"), 1)
        mount = run[run.index("--mount") + 1]
        options = dict(part.split("=") for part in mount.split(","))
        source = Path(result.stdout.strip()) / options.pop("source")
        self.assertEqual(source.resolve(), directory)
        self.assertEqual(options, {"type": "bind", "target": "/workspace"})
        for flag in ("--env", "--env-file", "--ssh", "--volume", "--network", "--cpus", "--memory"):
            self.assertNotIn(flag, run)

    def test_interrupt_before_launch_exits_without_deleting_anything(self):
        self.install_container()
        result = self.launch(".", INTERRUPT_SETUP="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.calls(), [["system", "status", "--format", "json"]])

    def test_termination_cleans_up_only_the_affected_session(self):
        self.install_container()
        names = set()
        for event, code in [("CRASH", 137), ("CRASH", 137), ("TERMINATE", 143)]:
            (self.root / "calls").unlink(missing_ok=True)
            result = self.launch(".", **{event: "1"})
            self.assertEqual(result.returncode, code)
            run, cleanup = self.calls()[-2:]
            name = run[run.index("--name") + 1]
            self.assertEqual(cleanup, ["delete", "--force", name])
            names.add(name)
        self.assertEqual(len(names), 3)

    def launch_with_terminal_loss(self, operation, stderr=subprocess.PIPE):
        self.install_container()
        return subprocess.run(
            [sys.executable, "-I", "-c", TERMINAL_LOSS, operation],
            cwd=self.root, env={"CRASH": "1"}, stderr=stderr, text=True, timeout=5,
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
            (self.root / "calls").unlink(missing_ok=True)
            result = self.launch_with_terminal_loss("restore", stderr)
            self.assertEqual(result.returncode, 137, result.stderr)
            if stderr == subprocess.PIPE:
                self.assertIn("restore terminal", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
            run, cleanup = self.calls()
            name = run[run.index("--name") + 1]
            self.assertEqual(cleanup, ["delete", "--force", name])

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

    def test_requires_exactly_one_directory(self):
        for arguments in [(), (".", ".")]:
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("usage: sbx", result.stderr)
                self.assertIn("directory", result.stderr)
