from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from rich.color import Color
from rich.console import Console
from rich.text import Text

import sbx
from sbx.workspace.persistent import project_identity
from workspace_runtime import interrupt_second_status, isolated_foreground, Container
from test_launch import LaunchCase, redirect_descriptor


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.home / "project"
        self.workspace.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), NO_COLOR="1", COLUMNS="90"))
        self.enterContext(patch("shutil.which", side_effect=lambda name: f"/fake/{name}"))
        self.enterContext(patch("signal.signal"))
        self.container = Container()
        self.enterContext(self.container.tools())
        self.enterContext(patch("sbx.runtime.ownership.foreground", isolated_foreground))
        self.container.status = 37
        self.enterContext(patch("subprocess.run", side_effect=self.container))
        self.enterContext(patch("subprocess.Popen", self.container.client))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.errors.isatty = lambda: True

    def launch(self, *args):
        with patch("sys.argv", ["sbx", "-w", str(self.workspace), *args]):
            return sbx.main()

    def test_default_disposable_reports_managed_setup_before_guest_and_removal_afterwards(self):
        at_guest = []

        def observe(args):
            if args[:2] == ["exec", "-it"]:
                at_guest.append(self.errors.getvalue())
            if args[:2] == ["delete", "--force"]:
                self.assertIn("[+] Removing", self.errors.getvalue())
                self.assertNotIn("Removed", self.errors.getvalue())

        self.container.before = observe
        self.assertEqual(self.launch("-e"), 37)
        start, = at_guest
        self.assertIn("[+] Running 3/3 (ephemeral)", start)
        self.assertNotRegex(start, "Remov|Stopping")
        self.assertRegex(start, r"(?s)Building ubuntu.*FINISHED.*✔ Sandbox +ubuntu +Created.*✔ Sandbox +ubuntu +Started")
        self.assertRegex(start, r"✔ Network +gateway +Ready +\d+\.\ds *\n\Z")
        self.assertRegex(self.errors.getvalue()[len(start):], r"✔ Sandbox +ubuntu +Removed +\d+\.\ds")
        self.assertEqual(self.output.getvalue(), "")

    def test_new_and_retained_sandbox_report_only_measured_work_before_guest(self):
        at_guest = []

        def observe(args):
            if args[0] in ("workspace-create", "start"):
                clock.return_value += 0.4 if args[0] == "workspace-create" else 0.7
            if args[:2] == ["exec", "-it"]:
                at_guest.append(self.errors.getvalue())

        self.container.before = observe
        with patch("sbx.progress.monotonic", return_value=100) as clock:
            for _ in range(2):
                self.errors.seek(0)
                self.errors.truncate()
                self.assertEqual(self.launch(), 37)
        first, resumed = at_guest
        self.assertRegex(first, r"(?s)FINISHED.*\[\+\] Running 3/3.*✔ Sandbox +ubuntu +Created +0\.4s")
        self.assertIn("[+] Running 2/2", resumed)
        self.assertNotRegex(resumed, "Created|Reused")
        for receipt in at_guest:
            duration = "0.7" if receipt == first else "1.1"
            self.assertRegex(receipt, rf"✔ Sandbox +ubuntu +Started +{re.escape(duration)}s")
            self.assertRegex(receipt, r"✔ Network +gateway +Ready +\d+\.\ds *\n\Z")
            self.assertNotRegex(receipt, "Stopping|READY|\x1b")
        self.assertEqual(self.output.getvalue(), "")

    def test_elapsed_time_advances_while_create_is_blocked(self):
        refreshed = threading.Event()
        write = self.errors.write

        def record(value):
            if "Creating 1.0s" in value:
                refreshed.set()
            return write(value)

        def wait_for_update(args):
            if args[0] == "workspace-create":
                clock.return_value += 1
                self.assertTrue(refreshed.wait(3), "no elapsed update during creation")
                self.assertNotIn("Created", self.errors.getvalue())

        self.container.before = wait_for_update
        with patch.object(self.errors, "write", record), patch("sbx.progress.monotonic", return_value=100) as clock:
            self.assertEqual(self.launch(), 37)
        self.assertRegex(self.errors.getvalue(), r"✔ Sandbox +ubuntu +Created +1\.0s")

    def use_interactive_terminal(self):
        self.enterContext(patch.dict(os.environ, TERM="xterm-256color"))
        self.enterContext(patch("sys.stdin", io.StringIO())).isatty = lambda: True
        self.output.isatty = lambda: True

    def test_persistent_startup_is_silent_from_gate_release_through_guest_entry(self):
        self.use_interactive_terminal()
        (self.home / "listening").write_text("")
        releases = []
        entries = []

        def launch(*args):
            starts.append(self.errors.tell())
            self.assertEqual(self.launch(*args), 37)

        def observe(args):
            if args[0] == "release":
                key, _ = project_identity(self.workspace)
                lock = self.home / ".sbx/state" / f"{key}.lock"
                with lock.open() as file, self.assertRaises(BlockingIOError):
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                releases.append(self.errors.getvalue())
            if args[:2] == ["exec", "-it"]:
                entries.append(self.errors.getvalue())
                if len(entries) == 1:
                    launch()

        self.container.before = observe
        for ports in ((), ("-f", "3000")):
            with self.subTest(ports=ports):
                self.workspace = self.home / ("forwarded" if ports else "local")
                self.workspace.mkdir()
                starts = []
                releases.clear()
                entries.clear()
                launch(*ports)
                launch(*ports)
                self.assertEqual(len(releases), 3)  # Create, join, reopen.
                self.assertEqual(releases, entries)
                statuses = (("Created", "Started"), ("Reused",), ("Started",))
                for start, release, expected in zip(starts, releases, statuses, strict=True):
                    receipt = release[start:]
                    self.assertRegex(receipt, r"Running\s+([1-9]\d*)/\1\b")
                    for status in expected:
                        self.assertIn(status, receipt)
                    if ports:
                        self.assertIn("Monitoring", receipt)
                    self.assertTrue(receipt.endswith("\x1b[2J\x1b[H"))

    def test_interactive_entry_clears_only_the_visible_screen_after_startup(self):
        self.use_interactive_terminal()
        (self.home / "listening").write_text("")
        handoffs = []

        def observe(args):
            if args[0] == "release" or (mode and args[:2] == ["exec", "-it"]):
                handoffs.append(self.errors.getvalue())

        self.container.before = observe
        for mode in ((), ("-e",)):
            for ports in ((), ("-f", "3000")):
                with self.subTest(mode=mode, ports=ports):
                    self.errors.seek(0)
                    self.errors.truncate()
                    self.assertEqual(self.launch(*mode, *ports), 37)
                    handoff = handoffs.pop()
                    if ports:
                        self.assertIn("Monitoring", handoff)
                    self.assertTrue(handoff.endswith("\x1b[2J\x1b[H"))
                    self.assertEqual(self.errors.getvalue().count("\x1b[2J"), 1)
                    self.assertNotIn("\x1b[3J", self.errors.getvalue())
                    self.assertEqual(self.output.getvalue(), "")

    def test_redirects_dumb_terminals_and_command_arguments_skip_screen_clear(self):
        self.use_interactive_terminal()
        for mode in ((), ("-e",)):
            with self.subTest(mode=mode):
                for stream in ("stdin", "stdout", "stderr"):
                    with patch(f"sys.{stream}.isatty", return_value=False):
                        self.assertEqual(self.launch(*mode), 37)
                with patch.dict(os.environ, TERM="dumb"):
                    self.assertEqual(self.launch(*mode), 37)
                with patch.object(self.container, "on_guest", return_value=37):
                    self.assertEqual(self.launch(*mode, "ubuntu", "--", "-c", "pwd"), 37)
                self.assertNotIn("\x1b", self.errors.getvalue() + self.output.getvalue())

    def test_setup_failure_leaves_the_terminal_intact(self):
        self.use_interactive_terminal()
        self.container.guest_error = "prepare"
        with self.assertRaisesRegex(SystemExit, "target"):
            self.launch()
        self.assertIn("Failed", self.errors.getvalue())
        self.assertNotIn("\x1b", self.errors.getvalue() + self.output.getvalue())

    def test_failed_release_upload_does_not_clear_or_report_success(self):
        self.use_interactive_terminal()

        def fail_upload(command, **options):
            if command[1:3] == ["exec", "-i"] and any(
                str(arg).startswith("/opt/sbx/") and str(arg).endswith(".json") for arg in command
            ):
                request = json.loads(options["input"])
                if request.get("action") == "release":
                    return subprocess.CompletedProcess(command, 1)
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=fail_upload), self.assertRaisesRegex(SystemExit, "exec failed"):
            self.launch()
        self.assertNotIn("\x1b", self.errors.getvalue() + self.output.getvalue())
        self.assertIn("Failed", self.errors.getvalue())
        self.assertFalse(self.container.guest_commands)

    def test_guest_line_is_not_overwritten_by_cleanup(self):
        def guest(args):
            if args[:2] == ["exec", "-it"]:
                self.errors.write("guest start\n")
                time.sleep(0.6)  # Leave the terminal with the guest across multiple refresh opportunities.
                self.errors.write("guest without newline")

        self.container.before = guest
        for mode in ((), ("-e",)):
            with self.subTest(mode=mode):
                self.assertEqual(self.launch(*mode), 37)
                self.assertIn("guest start\nguest without newline\n", self.errors.getvalue())
                self.errors.seek(0)
                self.errors.truncate()

    def test_redirected_or_broken_stderr_never_changes_admission_or_cleanup(self):
        (self.home / "listening").write_text("")
        with patch.dict(os.environ, FORCE_COLOR="1"), patch.object(self.errors, "isatty", return_value=False):
            self.assertEqual(self.launch("--forward", "3000"), 37)
            self.assertEqual(self.launch("-e"), 37)
            self.assertEqual(self.errors.getvalue(), "")
        with patch.object(self.errors, "write", side_effect=BrokenPipeError):
            self.assertEqual(self.launch(), 37)
        with redirect_stderr(None):
            self.assertEqual(self.launch("-e"), 37)
        self.assertFalse(list(self.home.glob("vm-*")))
        self.assertEqual(len(list(self.home.glob(".sbx/state/*.ext4"))), 1)
        self.assertEqual(self.output.getvalue(), "")

    def test_last_exit_reports_stop_only_after_confirmation_and_preserves_guest_status(self):
        def observe(args):
            if args[0] == "stop":
                self.assertIn("[+] Stopping", self.errors.getvalue())
                self.assertNotIn("Stopped", self.errors.getvalue())
                clock.return_value += 0.6

        self.container.before = observe
        with patch("sbx.progress.monotonic", return_value=100) as clock:
            self.assertEqual(self.launch(), 37)
            self.assertRegex(self.errors.getvalue(), r"(?s)\[\+\] Stopping 1/1.*✔ Sandbox +ubuntu +Stopped +0\.6s")
            self.errors.seek(0)
            self.errors.truncate()
            self.container.failed_stop_state = "stopped"
            self.assertEqual(self.launch(), 37)
        text = self.errors.getvalue()
        self.assertRegex(text, r"(?s)\[\+\] Stopping 0/1.*✘ Sandbox +ubuntu +Failed +0\.6s")
        self.assertNotIn("Stopped", text)
        self.assertIn("cleanup", text)

    def test_successful_stop_without_confirmation_reports_failure_and_preserves_guest_status(self):
        stop_target = None
        confirmed_stop_attempts = []

        def still_running(args):
            nonlocal stop_target
            if args[0] == "stop":
                stop_target = args[1]
            elif args == ["inspect", stop_target]:
                disk = self.home / ("vm-" + stop_target)
                row = json.loads(disk.read_text())
                if row["status"]["state"] == "stopped":
                    confirmed_stop_attempts.append(stop_target)
                    row["status"]["state"] = "running"
                    disk.write_text(json.dumps(row))

        self.container.before = still_running
        self.assertEqual(self.launch(), 37)
        name, _ = self.container.guest_commands[0]
        self.assertEqual(confirmed_stop_attempts, [name])
        text = self.errors.getvalue()
        self.assertRegex(text, r"(?s)\[\+\] Stopping 0/1.*✘ Sandbox +ubuntu +Failed +\d+\.\ds")
        self.assertNotIn("Stopped", text)
        self.assertIn("cleanup", text)

    def test_port_monitoring_is_counted_once_per_worker_port_before_guest(self):
        (self.home / "listening").write_text("")
        at_guest = []

        def observe(args):
            if args[:2] == ["exec", "-it"]:
                at_guest.append(self.errors.getvalue())

        self.container.before = observe
        for mode in ((), ("-e",)):
            self.errors.seek(0)
            self.errors.truncate()
            with self.subTest(mode=mode):
                self.assertEqual(self.launch(*mode, "--forward", "3000", "--forward", "5173", "--forward", "3000"), 37)
                receipt = at_guest.pop()
                self.assertIn("[+] Running 5/5", receipt)
                self.assertEqual(receipt.count("Monitoring"), 2)
                for port in (3000, 5173):
                    self.assertRegex(receipt, rf"(?m)✔ Port +127\.0\.0\.1:{port} +Monitoring *$")
                self.assertNotRegex(receipt, "Published|Bound")

    def test_unavailable_worker_blocks_persistent_start_before_reporting_monitoring(self):
        (self.home / "invalid").write_bytes(b"4\nprivate-marker")
        with self.assertRaisesRegex(SystemExit, "monitor"):
            self.launch("-f", "3000")
        receipt = self.errors.getvalue()
        self.assertIn("Failed", receipt)
        self.assertNotIn("Monitoring", receipt)
        self.assertNotIn("private-marker", receipt)
        self.assertEqual(self.container.guest_commands, [])
        self.assertEqual(list(self.home.glob(".sbx/state/*.lease")), [])

    def test_unavailable_worker_thread_does_not_strand_a_persistent_gateway(self):
        (self.home / "listening").write_text("")

        for module, attempt in (("workspace.publish", 1), ("workspace.publish", 2), ("runtime.network", 1)):
            starts = 0
            self.workspace = self.home / f"{module}-{attempt}"
            self.workspace.mkdir()

            class UnavailableWorker(threading.Thread):
                def start(self):
                    nonlocal starts
                    starts += 1
                    if starts == attempt:
                        raise RuntimeError("cannot start worker thread")
                    super().start()

            with self.subTest(module=module, attempt=attempt):
                with patch(f"sbx.{module}.threading", wraps=threading, Thread=UnavailableWorker):
                    with self.assertRaisesRegex(SystemExit, "monitor|gateway"):
                        self.launch("-f", "3000")
                self.assertNotIn("Monitoring", self.errors.getvalue())
                self.assertEqual(self.container.guest_commands, [])
                self.assertEqual(list(self.home.glob(".sbx/state/*.lease")), [])

    def test_unavailable_worker_never_reports_monitoring(self):
        self.use_interactive_terminal()
        startup_attempted = threading.Event()
        unavailable = RuntimeError("monitor worker unavailable")

        class UnavailableWorker(threading.Thread):
            def start(self):
                startup_attempted.set()
                raise unavailable

        with patch("sbx.workspace.publish.threading", wraps=threading, Thread=UnavailableWorker):
            with self.assertRaisesRegex(SystemExit, str(unavailable)):
                self.launch("-e", "--forward", "3000")
        self.assertEqual(list(self.home.glob("vm-*")), [])
        self.assertTrue(startup_attempted.is_set())
        receipt = self.errors.getvalue()
        self.assertNotIn("\x1b", receipt + self.output.getvalue())
        self.assertNotIn("Monitoring", receipt)
        self.assertRegex(receipt, r"✘ Port +monitor +Failed")

    def test_join_reuses_live_sandbox_and_detaches_with_remaining_process_count(self):
        joined = []

        def join(args):
            if args[:2] == ["exec", "-it"]:
                self.container.before = lambda args: None
                offset = self.errors.tell()
                self.assertEqual(self.launch(), 37)
                joined.append(self.errors.getvalue()[offset:])

        self.container.before = join
        self.assertEqual(self.launch(), 37)
        receipt, = joined
        self.assertRegex(receipt, r"(?s)\[\+\] Running 1/1.*✔ Sandbox +ubuntu +Reused")
        self.assertNotRegex(receipt, "Creat|Start|Stopp")
        self.assertRegex(receipt, r"Detached.*1 Process remaining")
        self.assertEqual(self.errors.getvalue().count("Stopped"), 1)
        self.assertEqual(len(self.container.guest_commands), 2)

    def test_uncertain_guest_neither_stops_nor_detaches(self):
        self.container.receipt = b"bad receipt"
        with tempfile.TemporaryFile() as error, redirect_descriptor(2, error.fileno()):
            with self.assertRaises(KeyboardInterrupt), patch.object(self.container, "before", interrupt_second_status()):
                self.launch()
        self.assertNotRegex(self.errors.getvalue(), "Stopping|Stopped|Detached")
        self.container.receipt = None
        name, = (disk.stem for disk in self.home.glob(".sbx/state/*.ext4"))
        state = self.home / ".sbx/state"
        key = json.loads((state / f"{name}.json").read_text())["key"]
        nonce, = json.loads((state / f"{key}.json").read_text())["processes"]
        self.assertTrue((state / f"owner-{nonce}.lease").is_file())

    def manage(self, *args, answer=""):
        self.errors.seek(0)
        self.errors.truncate()
        terminal = io.StringIO(answer + "\n")
        terminal.isatty = lambda: True
        with patch("sys.argv", ["sbx", *args]), patch("sys.stdin", terminal):
            return sbx.main()

    def test_management_recovery_stops_once(self):
        self.container.receipt = b"bad status"
        with (
            tempfile.TemporaryFile() as error, redirect_descriptor(2, error.fileno()), self.assertRaises(KeyboardInterrupt),
            patch.object(self.container, "before", interrupt_second_status()),
        ):
            self.launch()
        self.container.receipt = None
        name, = (disk.stem for disk in self.home.glob(".sbx/state/*.ext4"))
        self.assertEqual(self.manage("stop", "--recover", name, answer=name), 0)
        self.assertRegex(self.errors.getvalue(), r"(?s)\[\+\] Stopping 1/1.*✔ Sandbox +ubuntu +Stopped")
        self.assertEqual(self.manage("stop", name), 0)
        self.assertEqual(self.errors.getvalue(), "")

    def test_management_removal_requires_confirmation(self):
        self.assertEqual(self.launch(), 37)
        name, = (disk.stem for disk in self.home.glob(".sbx/state/*.ext4"))
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.manage("rm", name, answer="no")
        self.assertNotRegex(self.errors.getvalue(), "Removing|Removed")
        self.assertEqual(self.manage("rm", name, answer=name), 0)
        self.assertRegex(self.errors.getvalue(), r"(?s)\[\+\] Removing 1/1.*✔ Sandbox +ubuntu +Removed")

    def test_management_stop_failure_is_not_reported_as_stopped(self):
        self.container.receipt = b"bad status"
        with self.assertRaises(KeyboardInterrupt), patch.object(self.container, "before", interrupt_second_status()):
            self.launch()
        self.container.receipt = None
        name, = (disk.stem for disk in self.home.glob(".sbx/state/*.ext4"))
        self.container.failed_stop_state = "stopped"
        with self.assertRaises(SystemExit) as failure:
            self.manage("stop", "--recover", name, answer=name)
        self.assertEqual(failure.exception.code, 9)
        self.assertRegex(self.errors.getvalue(), r"(?s)\[\+\] Stopping 0/1.*✘ Sandbox +ubuntu +Failed")
        self.assertNotIn("Stopped", self.errors.getvalue())

    def test_failed_inspection_does_not_confirm_create_or_start(self):
        def unavailable(args):
            nonlocal pending
            if args[0] in ("workspace-create", "start"):
                pending = args[0]
            if args[0] == "inspect" and pending == phase:
                raise OSError("inspection unavailable")

        self.container.before = unavailable
        for phase, result, count in (("workspace-create", "Created", "0/1"), ("start", "Started", "1/2")):
            pending = None
            self.workspace = self.home / phase
            self.workspace.mkdir()
            self.errors.seek(0)
            self.errors.truncate()
            with self.subTest(phase=phase):
                with self.assertRaisesRegex(SystemExit, "cannot verify the workspace VM"):
                    self.launch()
                text = self.errors.getvalue()
                self.assertIn(f"[+] Running {count}", text)
                self.assertRegex(text, r"✘ Sandbox +ubuntu +Failed +\d+\.\ds")
                self.assertNotIn(result, text)
                self.assertNotIn("Ready", text)
        self.assertFalse(self.container.guest_commands)

    def test_dead_gateway_reports_failure_not_readiness(self):
        os.environ.pop("NO_COLOR")
        with patch.dict(os.environ, TERM="xterm", NETWORK_REPLY="ERROR\n", EXIT_NETWORK="1"):
            with self.assertRaisesRegex(SystemExit, "network"):
                self.launch()
        receipt = Text.from_ansi(self.errors.getvalue())
        self.assertRegex(receipt.plain, r"✘ Network +gateway +Failed +\d+\.\ds")
        self.assertNotIn("Ready", receipt.plain)
        self.assertFalse(self.container.guest_commands)
        console = Console()
        header = receipt.get_style_at_offset(console, receipt.plain.index("Running"))
        self.assertTrue(header.bold)
        self.assertEqual(header.color.number, Color.parse("cyan").number)
        for status, color in (("Started", "green"), ("Failed", "red")):
            style = receipt.get_style_at_offset(console, receipt.plain.index(status))
            self.assertEqual(style.color.number, Color.parse(color).number)
        self.assertTrue(receipt.get_style_at_offset(console, receipt.plain.rindex("s")).dim)


class DisposableProgressTests(LaunchCase):
    def test_failed_removal_does_not_hide_guest_failure_or_report_removed(self):
        self.delete_status = 1
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.dict(os.environ, NO_COLOR="1", COLUMNS="90")):
            self.assertEqual(self.launch("-e", "codex", "-w", self.workspace), 37)
        text = errors.getvalue()
        self.assertIn("[+] Running 3/3 (ephemeral)", text)
        self.assertRegex(text, r"(?s)\[\+\] Removing 0/1.*✘ Sandbox +codex +Failed +\d+\.\ds")
        self.assertNotIn("Removed", text)
        warning = f"WARNING: cannot confirm cleanup of {self.instance['id']}: failed"
        self.assertEqual(text.splitlines().count(warning), 1)
        self.assertEqual(text.count(self.instance["id"]), 1)
        self.errors.seek(0)
        self.assertEqual(self.errors.read(), b"")
