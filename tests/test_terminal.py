from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import textwrap
import unittest
from unittest.mock import patch

from rich.text import Text

import sbx
from fixtures import CA
from test_sbx import install_client


RUN_WITH_CONTAINER = """
import os
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv.pop(1))
from workspace_runtime import isolated_foreground, Container
from sbx import main

runtime = Container()
if "GATEWAY_TIMEOUT" in os.environ:
    patch("select.select", return_value=([], [], [])).start()
with (
    patch("shutil.which", side_effect=lambda name: None if name == os.getenv("MISSING") else f"/fake/{name}"),
    runtime.tools(), patch("sbx.runtime.ownership.foreground", isolated_foreground),
    patch("subprocess.run", side_effect=runtime), patch("subprocess.Popen", runtime.client),
):
    sys.exit(main())
"""


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.home / "work").mkdir()

    def run_cli(self, *args, is_stderr_tty=True, status=1, use_runtime=False, **environment):
        (self.home / "calls").unlink(missing_ok=True)
        command = [shutil.which("sbx")]
        if use_runtime:
            command = [sys.executable, "-I", "-c", RUN_WITH_CONTAINER, Path(__file__).parent]
        master, terminal = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, terminal)
        # A build receipt can fill the PTY before the child exits.
        with ThreadPoolExecutor(max_workers=1) as pool:
            child = pool.submit(
                subprocess.run, [*command, *args], cwd=self.home / "work",
                env={"HOME": str(self.home), "PATH": str(self.home), "TERM": "xterm", "COLUMNS": "160", **environment},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if is_stderr_tty else terminal,
                stderr=terminal if is_stderr_tty else subprocess.PIPE, timeout=5,
            )
            output = b""
            while not child.done() or select.select([master], [], [], 0)[0]:
                if select.select([master], [], [], 0.02)[0]:
                    output += os.read(master, 65536)
            result = child.result()
        errors = output.replace(b"\r\n", b"\n") if is_stderr_tty else result.stderr
        self.assertEqual(result.returncode, status, errors)
        return (result.stdout if is_stderr_tty else output), errors

    def cli(self, *args, stdout=b"", **options):
        output, errors = self.run_cli(*args, **options)
        self.assertEqual(output, stdout)
        return errors

    def install_client(self, script):
        kernel = self.home / "runtime/kernels/default.kernel-arm64"
        kernel.parent.mkdir(parents=True)
        kernel.touch()
        install_client(self.home, script)

    def test_disconnected_stderr_preserves_usage_exit_without_writing_to_stdout(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        os.close(reader)
        close_stderr = [sys.executable, "-I", "-c", "import os, sys; os.close(2); os.execv(sys.argv[1], sys.argv[1:])"]
        root = self.home / ".sbx"
        root.mkdir()
        root.chmod(0o777)
        for args in (("ls", "--bad"), ("stop", "wrong"), ("profiles",)):
            for prefix in ([], close_stderr):
                with self.subTest(args=args, stderr="absent" if prefix else "broken pipe"):
                    result = subprocess.run(
                        [*prefix, shutil.which("sbx"), *args], cwd=self.home / "work",
                        env={"HOME": str(self.home), "PATH": str(self.home)},
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=writer, timeout=5,
                    )
                    self.assertEqual((result.returncode, result.stdout), (2, b""))

    def test_piped_help_ignores_forced_color(self):
        output, errors = self.run_cli("--help", status=0, FORCE_COLOR="1")
        self.assertEqual(errors, b"")
        self.assertTrue(output.startswith(b"usage: sbx "), output)
        self.assertNotIn(b"\x1b", output)

    def test_piped_argument_errors_keep_original_bytes_even_with_forced_color(self):
        option = "--bad\x1b[2J"
        error = self.cli("ls", option, status=2, is_stderr_tty=False, FORCE_COLOR="1")
        self.assertTrue(error.startswith(b"usage: sbx ls [-h]"))
        self.assertNotIn(b"\x1b", error.split(b"sbx ls: error:")[0])
        self.assertTrue(error.endswith(b"\nsbx ls: error: unrecognized arguments: " + option.encode() + b"\n"))

    def test_terminal_argument_errors_escape_controls_and_keep_command_usage(self):
        option = "--bad\x1b[2J[red]text[/red]\n\u202e"
        plain = self.cli("ls", option, status=2, NO_COLOR="", FORCE_COLOR="1")
        self.assertTrue(plain.startswith(b"usage: sbx ls [-h]"), plain)
        self.assertIn(b"[ID]\nERROR: ", plain)
        self.assertIn(rb"--bad\x1b[2J[red]text[/red]\n\u202e", plain)
        self.assertNotIn(b"\x1b", plain)
        colored = self.cli("ls", option, status=2)
        self.assertIn(b"\x1b[", colored)
        self.assertNotIn(b"\x1b[2J", colored)
        self.assertEqual(Text.from_ansi(colored.decode()).plain.splitlines(), plain.decode().splitlines())

    def test_invalid_id_explains_both_formats_only_on_a_terminal(self):
        pipe = self.cli("rm", "BAD", status=2, is_stderr_tty=False)
        self.assertEqual(pipe, b"usage: sbx rm [-h] ID\nsbx rm: error: argument ID: invalid parse_id value: 'BAD'\n")
        error = self.cli("rm", "BAD", status=2, NO_COLOR="")
        self.assertIn(b"usage: sbx rm", error)
        self.assertIn(b"ERROR:", error)
        self.assertIn(b"full persistent ID", error)
        self.assertIn(b"12 lowercase hexadecimal digits", error)
        self.assertNotIn(b"parse_id", error)

    def test_image_failure_distinguishes_a_missing_tag_from_incompatible_metadata(self):
        self.cli("build", "ubuntu", use_runtime=True, status=0, is_stderr_tty=False)
        tag = self.home / "tag-sbx-ubuntu:latest"
        row = json.loads(tag.read_bytes())
        tag.unlink()
        for problem, action in (("missing", "container image list"), ("incompatible", "container image inspect")):
            with self.subTest(problem=problem):
                if problem == "incompatible":
                    row["variants"][0]["platform"]["architecture"] = "amd64"
                    tag.write_text(json.dumps(row))
                pipe = self.cli("-e", "ubuntu", "-w", ".", use_runtime=True, is_stderr_tty=False)
                self.assertEqual(pipe, b"sbx: missing or incompatible Linux ARM64 sandbox image: sbx/ubuntu:latest\n")
                error = self.cli("-e", "ubuntu", "-w", ".", use_runtime=True, NO_COLOR="1").decode()
                self.assertIn(f"ERROR: {problem}", error)
                self.assertIn("Linux ARM64", error)
                self.assertIn("sbx/ubuntu:latest", error)
                self.assertNotRegex(error, "missing or incompatible|sbx build")
                self.assertIn(action, error)

    def test_stale_trust_identifies_the_disk_and_host_trust_without_exposing_certificates(self):
        self.addCleanup(os.umask, os.umask(0o077))
        anchor = self.home / "host-cas"
        anchor.write_bytes(CA)
        launch = ("-w", ".")
        self.cli(*launch, use_runtime=True, status=0, is_stderr_tty=False)
        disk, = self.home.glob(".sbx/runtime/*/disk.ext4")
        name = disk.parent.name
        anchor.write_bytes(b"private-marker")
        legacy = f"sbx: stale trust on {name}; review host CAs and recreate the sandbox\n"
        self.assertEqual(self.cli(*launch, use_runtime=True, is_stderr_tty=False), legacy.encode())
        error = self.cli(*launch, use_runtime=True, NO_COLOR="1").decode()
        self.assertIn("ERROR: stale trust", error)
        self.assertIn(name, error)
        self.assertIn("host CAs", error)
        self.assertRegex(error, "cannot be verified|cannot be validated|unverifiable")
        self.assertIn("trust_host_cas", error)
        self.assertNotRegex(error, "private-marker|sbx rm|recreate")

    def test_gateway_timeout_reports_the_missing_handshake_after_cleanup(self):
        for terminal in (False, True):
            with self.subTest(terminal=terminal):
                error = self.cli("-e", use_runtime=True, is_stderr_tty=terminal, GATEWAY_TIMEOUT="1", NO_COLOR="1")
                calls = [json.loads(line) for line in (self.home / "calls").read_text().splitlines()]
                name, = [call[1] for call in calls if call[0] == "start"]
                self.assertIn(["delete", "--force", name], calls)
                self.assertNotIn("exec", [call[0] for call in calls])
                if terminal:
                    self.assertIn(b"ERROR: network gateway timed out", error)
                    self.assertIn(name.encode(), error)
                    self.assertIn(b"READY", error)
                    self.assertIn(b"sbx-network", error)
                    self.assertIn(b"check", error.lower())
                else:
                    self.assertEqual(error, f"sbx: sbx-network timed out for {name}\n".encode())
        invalid = self.cli("-e", "-w", ".", use_runtime=True, NETWORK_REPLY="private-marker", NO_COLOR="1")
        self.assertIn(b"not ready", invalid)
        self.assertNotIn(b"timed out", invalid)
        self.assertNotIn(b"private-marker", invalid)

    def test_numeric_failures_leave_client_and_guest_output_alone(self):
        self.install_client('''
if arguments[0] == os.environ.get("FAIL_ACTION"):
    if arguments[0] == "exec":
        print("guest output", end="")
    print(os.environ["DETAIL"], file=sys.stderr)
    sys.exit(37)
''')
        detail = "sbx: [red]literal[/red]\x1b[0m"
        for action in ("start", "exec"):
            with self.subTest(action=action):
                output = b"guest output" if action == "exec" else b""
                errors = self.cli("-e", "-w", ".", status=37, stdout=output, FAIL_ACTION=action, DETAIL=detail)
                self.assertEqual(errors.count(detail.encode()), 1)
                self.assertNotIn(b"ERROR:", errors)

    def test_cleanup_warning_preserves_the_guest_signal_and_pipe_format(self):
        self.install_client('if arguments[0] == "exec":\n    os.kill(os.getpid(), signal.SIGKILL)\n')
        pipe = self.cli("-e", "-w", ".", status=137, DELETE="failed", is_stderr_tty=False)
        self.assertRegex(pipe, rb"^sbx: cannot confirm cleanup of sbx-[0-9a-f]{32}: delete failed\n\Z")
        error = self.cli("-e", "-w", ".", status=137, DELETE="failed", NO_COLOR="1")
        self.assertIn(b"WARNING: cannot confirm cleanup of sbx-", error)
        self.assertEqual(error.count(b"delete failed"), 1)
        self.assertNotIn(b"ERROR:", error)

    def test_unsafe_detail_is_literal_not_a_second_diagnosis(self):
        self.install_client('if arguments[:2] == ["image", "inspect"]:\n    sys.exit(os.environ["DETAIL"])\n')
        detail = "[red]text[/red]\x1b[2J\r\n\u202esbx-network timed out for fake"
        legacy = f"sbx: cannot inspect sbx/ubuntu:latest: {detail}\n".encode()
        self.assertEqual(self.cli("-e", "ubuntu", "-w", ".", DETAIL=detail, is_stderr_tty=False), legacy)
        error = self.cli("-e", "ubuntu", "-w", ".", DETAIL=detail, NO_COLOR="1").decode()
        self.assertEqual(error.count("cannot inspect sbx/ubuntu:latest"), 1)
        self.assertEqual(error.count("ERROR: "), 1)
        diagnostic = error.partition("ERROR: ")[2]
        self.assertTrue(diagnostic.startswith("cannot inspect sbx/ubuntu:latest"), error)
        self.assertTrue(diagnostic.removesuffix("\n").isprintable(), error)
        self.assertIn("[red]text[/red]", diagnostic)
        self.assertNotIn("gateway", diagnostic)

    def test_unreadable_stderr_terminal_status_preserves_the_argument_error(self):
        for failure in (OSError, ValueError):
            stream = io.StringIO()
            with (
                self.subTest(failure=failure), patch.object(stream, "isatty", side_effect=failure),
                patch.dict(os.environ, HOME=str(self.home), PATH=str(self.home)),
                patch("sys.stderr", stream), patch("sys.argv", ["sbx", "rm", "BAD"]),
            ):
                with self.assertRaises(SystemExit) as error:
                    sbx.main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn("sbx rm: error:", stream.getvalue())

    def test_closed_stderr_does_not_replace_the_launch_failure(self):
        stream = io.StringIO()
        stream.close()
        with (
            patch.dict(os.environ, HOME=str(self.home), PATH=str(self.home)), patch("sys.stderr", stream),
            patch("sys.argv", ["sbx", "-w", str(self.home / "work")]), self.assertRaises(SystemExit) as failure,
        ):
            sbx.main()
        self.assertEqual(
            failure.exception.code, "sbx: install Apple Container: https://github.com/apple/container/releases",
        )

    def test_failed_stderr_flush_preserves_image_inventory_after_a_warning(self):
        flush_attempts = []

        def fail_flush():
            flush_attempts.append(errors.getvalue())
            raise OSError("disconnected")

        with (
            patch.dict(os.environ, HOME=str(self.home), PATH=str(self.home), NO_COLOR="1"),
            patch("sys.stderr", io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
            patch.object(errors, "flush", fail_flush), patch("sys.stdout", io.StringIO()) as output,
            patch("sys.argv", ["sbx", "images"]),
        ):
            self.assertEqual(sbx.main(), 0)
        self.assertIn("WARNING:", "".join(flush_attempts))
        self.assertRegex(output.getvalue(), r"ubuntu\s+builtin\s+unknown")

    def test_missing_tools_report_container_on_stderr_only(self):
        self.assertIn(b"ERROR: container not found on PATH", self.cli("ls", NO_COLOR="1"))
        legacy = b"sbx: install Apple Container: https://github.com/apple/container/releases\n"
        self.assertEqual(self.cli("-w", ".", is_stderr_tty=False, FORCE_COLOR="1"), legacy)
        colored = self.cli("-w", ".")
        self.assertIn(b"\x1b[", colored)
        plain = self.cli("-w", ".", NO_COLOR="1")
        self.assertEqual(Text.from_ansi(colored.decode()).plain.splitlines(), plain.decode().splitlines())
        self.assertTrue(plain.startswith(b"ERROR: "), plain)
        self.assertIn(b"PATH", plain)
        self.assertIn(b"install apple container", plain.lower())

    def test_missing_tools_report_network_helper_and_guest_installation(self):
        options = {"use_runtime": True, "MISSING": "sbx-network", "NO_COLOR": "1"}
        self.assertEqual(self.cli("-e", "-w", ".", is_stderr_tty=False, **options),
                         b"sbx: install sbx-network and sbx-network-guest\n")
        error = self.cli("-e", "-w", ".", **options)
        self.assertIn(b"ERROR: ", error)
        self.assertIn(b"sbx-network", error)
        self.assertIn(b"PATH", error)
        self.assertIn(b"sbx-network-guest", error)

    def test_missing_tools_report_unavailable_build_dependencies(self):
        for name in ("sbx-builder", "sbx-network"):
            with self.subTest(name=name):
                options = {"use_runtime": True, "MISSING": name, "NO_COLOR": "1"}
                pipe = self.cli("build", "ubuntu", "--no-config", is_stderr_tty=False, **options)
                legacy = b"sbx: install sbx-builder and sbx-network on PATH before building\n"
                self.assertEqual(pipe.splitlines(keepends=True)[-1], legacy)
                self.assertEqual(pipe.count(legacy), 1)
                error = self.cli("build", "ubuntu", "--no-config", **options)
                self.assertEqual(error.count(b"ERROR: "), 1)
                self.assertIn(name.encode(), error)
                self.assertIn(b"PATH", error)
                self.assertRegex(error.lower(), b"not found|unavailable|missing")


RUN_SHELL = """
import os
from subprocess import run
import sys
import termios
from unittest.mock import patch

from sbx import main

failure = sys.argv[1]
if failure:
    error = termios.error if failure == "termios.tcsetattr" else OSError
    patch(failure, side_effect=error("disconnected")).start()

# Observe the launcher's TTY, not the cleanup client's redirected stdin.
def run_client(command, **options):
    if command[1] == "host-cas":
        return run(command, **options)
    is_blocking = os.get_blocking(0)
    result = run(command, **options)
    if command[1] == "delete" and result.returncode == 0:
        print("cleanup blocking:", is_blocking, file=sys.stderr)
    return result

with patch("subprocess.run", run_client), patch("sbx.workspace.launch.prepare_runtime"):
    sys.argv = ["sbx", "--ephemeral", "-w", "work"]
    raise SystemExit(main())
"""


CRASHING_CLIENT = """
import tty
tty.setraw(0)
os.set_blocking(0, False)
os.kill(os.getpid(), signal.SIGKILL)
"""


class TerminalTests(unittest.TestCase):
    def setUp(self):
        master, self.terminal = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, self.terminal)

    def launch(self, client, failure=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "work").mkdir()
            install_client(root, 'if arguments[0] == "exec":\n' + textwrap.indent(client, "    "))
            result = subprocess.run(
                [sys.executable, "-I", "-c", RUN_SHELL, failure],
                cwd=root, env={"HOME": str(root), "PATH": str(root)},
                stdin=self.terminal, capture_output=True, text=True, timeout=5,
            )
            if failure == "os.get_blocking":
                self.assertFalse((root / "calls").exists(), "unexpected Container call before terminal validation")
            return result

    def test_unreadable_blocking_mode_prevents_launch(self):
        result = self.launch("import sys\nprint('called', file=sys.stderr)", failure="os.get_blocking")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("read terminal", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("called", result.stderr)

    def test_success_restores_blocking_stdin(self):
        os.set_blocking(self.terminal, True)
        result = self.launch("os.set_blocking(0, False)\nprint(os.get_blocking(0))")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "False")
        self.assertTrue(os.get_blocking(self.terminal))

    def test_guest_failure_restores_terminal_and_nonblocking_stdin(self):
        os.set_blocking(self.terminal, False)
        settings = termios.tcgetattr(self.terminal)
        result = self.launch("import tty\ntty.setraw(0)\nos.set_blocking(0, True)\nraise SystemExit(37)")
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertFalse(os.get_blocking(self.terminal))
        self.assertEqual(termios.tcgetattr(self.terminal), settings)

    def test_client_signal_restores_terminal_and_runs_cleanup_with_blocking_stdin(self):
        settings = termios.tcgetattr(self.terminal)
        result = self.launch(CRASHING_CLIENT)
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn("cleanup blocking: True", result.stderr)
        self.assertTrue(os.get_blocking(self.terminal))
        self.assertEqual(termios.tcgetattr(self.terminal), settings)

    def test_blocking_restore_error_preserves_termios_signal_and_cleanup(self):
        settings = termios.tcgetattr(self.terminal)
        result = self.launch(CRASHING_CLIENT, failure="os.set_blocking")
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertIn("restore terminal", result.stderr)
        self.assertIn("cleanup blocking:", result.stderr)
        self.assertEqual(termios.tcgetattr(self.terminal), settings)

    def test_termios_restore_error_preserves_guest_failure_and_blocking(self):
        result = self.launch(
            "import tty\ntty.setraw(0)\nos.set_blocking(0, False)\nraise SystemExit(37)",
            failure="termios.tcsetattr",
        )
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertIn("restore terminal", result.stderr)
        self.assertTrue(os.get_blocking(self.terminal))

    def test_restore_error_after_success_reports_failure(self):
        result = self.launch("os.set_blocking(0, False)", failure="os.set_blocking")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restore terminal", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
