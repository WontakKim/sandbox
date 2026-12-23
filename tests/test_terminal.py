import os
from pathlib import Path
import subprocess
import sys
import tempfile
import termios
import textwrap
import unittest

from test_sbx import CONTAINER_SETUP, install_network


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
    is_blocking = os.get_blocking(0)
    result = run(command, **options)
    if command[1] == "delete" and result.returncode == 0:
        print("cleanup blocking:", is_blocking, file=sys.stderr)
    return result

with patch("subprocess.run", run_client), patch("sbx.session.launch.prepare_runtime"):
    sys.argv = ["sbx", "--ephemeral", "work"]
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
            install_network(root)
            executable = root / "container"
            stub = CONTAINER_SETUP + 'if arguments[0] == "exec":\n' + textwrap.indent(client, "    ")
            executable.write_text(f"#!{sys.executable} -I\n" + stub)
            executable.chmod(0o755)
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
