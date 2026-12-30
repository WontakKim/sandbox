from contextlib import redirect_stderr, redirect_stdout
import io
from itertools import repeat
import os
import re
from subprocess import run
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from rich.color import Color
from rich.console import Console
from rich.text import Text

from sbx.progress import Progress
from fixtures import CA, OTHER_CA
from test_build import BuildCase
from test_launch import LaunchCase, redirect_descriptor
from test_trust import TrustCase


class ProgressTests(unittest.TestCase):
    def test_long_operation_and_step_durations_use_minutes_and_seconds(self):
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.dict(os.environ, NO_COLOR="1", COLUMNS="100"),
              patch("sbx.progress.monotonic", return_value=100) as clock, Progress("Building demo") as progress):
            progress.step("[image] build demo")
            clock.return_value += 134
            progress.step("[internal] verify demo")
            clock.return_value += 2.3
        self.assertRegex(errors.getvalue(),
                         r"(?s)Building demo 2m 16s .*FINISHED.*build demo +2m 14s.*verify demo +2\.3s")

    def test_receipt_tones_and_literal_labels(self):
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.dict(os.environ, TERM="xterm", COLUMNS="100")):
            os.environ.pop("NO_COLOR", None)
            with Progress("Building demo") as progress:
                progress.step("[internal] [red]literal[/red]\x1b[2J\nend")
                progress.reused()
        self.assertNotIn("\x1b[2J", errors.getvalue())
        receipt = Text.from_ansi(errors.getvalue())
        self.assertIn(r"[red]literal[/red]\x1b[2J\nend", receipt.plain)
        console = Console()
        header = receipt.get_style_at_offset(console, receipt.plain.index("[+]"))
        self.assertTrue(header.bold)
        self.assertEqual(header.color.number, Color.parse("cyan").number)
        self.assertIsNone(receipt.get_style_at_offset(console, receipt.plain.index("=>")).color)
        self.assertTrue(receipt.get_style_at_offset(console, receipt.plain.index("REUSED")).dim)
        self.assertTrue(receipt.get_style_at_offset(console, receipt.plain.rindex("s")).dim)


class AutoBuildProgressTests(LaunchCase, TrustCase):
    def test_only_missing_generations_trigger_one_receipt_before_the_guest(self):
        at_guest = []

        def guest(command, environment):
            at_guest.append(errors.getvalue())
            return 37

        self.runtime.on_guest = guest
        args = ("ubuntu", "-w", self.workspace)
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.dict(os.environ, NO_COLOR="1", COLUMNS="100")):
            self.assertEqual(self.launch(*args), 37)
            first = at_guest[0]
            self.assertIn("[+] Building ubuntu", first)
            self.assertEqual(len(re.findall(r"\[\+\] Building ubuntu [^\r\n]*FINISHED", first)), 1)
            self.assertRegex(first, r"(?s)FINISHED.*\[image\] build ubuntu.*\[trust\].*host CAs")
            self.assertNotIn("REUSED", first)
            self.assertEqual(self.launch(*args), 37)
            self.assertEqual(errors.getvalue().count("[+] Building"), first.count("[+] Building"))
            self.host_cas = OTHER_CA
            other = self.home / "other"
            other.mkdir()
            self.assertEqual(self.launch("ubuntu", "-w", other), 37)
            changed = errors.getvalue()[len(first):]
            self.assertIn("REUSED", changed)
            self.assertNotIn("[image] build ubuntu", changed)
            self.assertIn("[trust] build", changed)
        self.assertEqual(len(self.builds), 3)

    def test_redirected_first_launch_is_silent_even_with_forced_color(self):
        with redirect_stderr(io.StringIO()) as errors, patch.dict(os.environ, FORCE_COLOR="1"):
            self.assertEqual(self.launch("ubuntu", "-w", self.workspace), 37)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(errors.getvalue(), "")


class TrustProgressTests(TrustCase):
    def test_trust_build_reports_real_stages_and_reuse_without_ca_material(self):
        self.expected_downloads["sbx/codex"] = CA
        with redirect_stderr(io.StringIO()) as first:
            self.assertEqual(self.build("codex"), 0)
        self.assertNotIn("REUSED", first.getvalue())
        self.assertNotIn("CERTIFICATE", first.getvalue())
        self.assertNotIn(CA.decode().splitlines()[1], first.getvalue())
        self.assertRegex(first.getvalue(), r"(?s)build ubuntu.*build codex.*\[trust\].*host CAs.*verify.*publish")
        self.expected_downloads["sbx/codex"] = CA
        with redirect_stderr(io.StringIO()) as second:
            self.assertEqual(self.build("codex"), 0)
        self.assertRegex(second.getvalue(), r"(?s)parent ubuntu.*REUSED.*build codex.*\[trust\].*build.*host CAs")
        self.assertEqual(second.getvalue().count("REUSED"), 1)

        replace = os.replace

        def fail_publication(source, target, **options):
            if target.startswith("trust-"):
                raise OSError("failed publication")
            return replace(source, target, **options)

        self.expected_downloads["sbx/codex"] = CA
        with (patch("os.replace", side_effect=fail_publication),
              redirect_stderr(io.StringIO()) as failed, self.assertRaisesRegex(SystemExit, "failed publication")):
            self.build("codex")
        self.assertRegex(failed.getvalue(), r"\[trust\].*publish.*\n#\d+ ERROR")


class BuildProgressTests(BuildCase):
    def test_live_elapsed_advances_while_the_builder_blocks_without_redirecting_io(self):
        advanced = threading.Event()

        class Terminal(io.StringIO):
            def isatty(self):
                return True

            def write(self, value):
                count = super().write(value)
                if re.search(r"\[image\] build ubuntu +(?:0\.[1-9]|[1-9]\d*\.\d)s", value):
                    advanced.set()
                return count

        def container(command, **options):
            if command[1] == "build":
                helper = "import os; os.write(1, b'builder output\\n'); os.write(2, b'builder diagnostic\\n')"
                options.setdefault("timeout", 5)
                result = run([sys.executable, "-I", "-c", helper], **options)
                self.assertEqual(result.returncode, 0)
            return self.container(command, **options)

        def wait_for_update(stage):
            self.assertIs(sys.stdout, output)
            self.assertIs(sys.stderr, terminal)
            self.assertIn("[image] build ubuntu", terminal.getvalue())
            self.assertNotIn("FINISHED", terminal.getvalue())
            self.assertTrue(advanced.wait(3), "no elapsed update during builder call")

        self.on_build = wait_for_update
        before = threading.enumerate()
        with (tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr,
              redirect_descriptor(1, stdout.fileno()), redirect_descriptor(2, stderr.fileno()),
              redirect_stderr(Terminal()) as terminal, redirect_stdout(io.StringIO()) as output,
              patch("subprocess.run", side_effect=container), patch.dict(os.environ, NO_COLOR="1", COLUMNS="100")):
            self.assertEqual(self.build("ubuntu"), 0)
            stdout.seek(0)
            stderr.seek(0)
            self.assertEqual(stdout.read(), b"builder output\n")
            self.assertEqual(stderr.read(), b"builder diagnostic\n")
        self.assertFalse(set(threading.enumerate()).difference(before))
        self.assertEqual(output.getvalue(), "")
        self.assertRegex(terminal.getvalue(), r"(?s)FINISHED.*\[image\] build ubuntu +(?:0\.[1-9]|[1-9]\d*\.\d)s")

    def test_terminal_receipt_counts_the_real_steps_in_one_operation(self):
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.dict(os.environ, TERM="xterm", COLUMNS="100"), redirect_stdout(io.StringIO()) as output):
            os.environ.pop("NO_COLOR", None)
            self.assertEqual(self.build("codex"), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("\x1b[", errors.getvalue())
        text = Text.from_ansi(errors.getvalue()).plain
        header = re.search(r"\[\+\] Building codex \d+\.\ds \((\d+)/\1\) FINISHED", text)
        self.assertIsNotNone(header, text)
        rows = text[header.end():].splitlines()[1:]
        self.assertEqual(len(rows), int(header[1]))
        for row in rows:
            self.assertRegex(row, r"^ => \[\w+\].* \d+\.\ds$")
        receipt = " ".join(rows)
        self.assertRegex(receipt, r"\[internal\].*\[image\] build ubuntu.*\[image\] build codex.*publish")
        actions = []
        for call in self.calls:
            if call[0] == "build":
                stage = call[call.index("--tag") + 1]
                actions.append(("build", stage.removeprefix("sbx/").split(":")[0]))
            elif call[:2] == ["image", "tag"]:
                actions.append(("publish", call[-1]))
        self.assertEqual(re.findall(r"\[image\] (build|publish) (\S+)", receipt), actions)
        self.assertNotIn("%", text)
        self.assertNotIn("REUSED", text)
        self.assertNotIn("CACHED", text)

    def test_failed_or_interrupted_build_never_counts_as_finished(self):
        for code, result, status in ((17, 17, "ERROR"), (-2, 130, "CANCELED")):
            self.build_status = code
            with (self.subTest(code=code), redirect_stderr(io.StringIO()) as errors,
                  patch.object(errors, "isatty", return_value=True), patch.dict(os.environ, NO_COLOR="1", COLUMNS="100"),
                  self.assertRaises(SystemExit) as failure):
                self.build("ubuntu")
            self.assertEqual(failure.exception.code, result)
            text = errors.getvalue()
            self.assertNotIn("\x1b", text)
            self.assertNotIn("FINISHED", text)
            self.assertNotIn("publish", text)
            header = re.search(rf"\((\d+)/(\d+)\) {status}", text)
            self.assertIsNotNone(header, text)
            self.assertLess(int(header[1]), int(header[2]))
            self.assertRegex(text, rf"\[image\].*ubuntu.*{status}.*\d+\.\ds\n$")

    def test_redirected_steps_bracket_real_work_without_color_or_secrets(self):
        with (redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output,
              patch.dict(os.environ, FORCE_COLOR="1")):
            self.on_build = lambda stage: self.assertRegex(errors.getvalue(), r"\[image\].*ubuntu\n$")
            self.on_tag = lambda source, target: self.assertRegex(errors.getvalue(), r"publish.*\n$")
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(output.getvalue(), "")
        text = errors.getvalue()
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\r", text)
        self.assertNotIn(self.builder_calls[0][4], text)
        self.assertNotIn("REUSED", text)
        self.assertNotIn("CACHED", text)
        self.assertRegex(text, r"(?s)\[image\].*build.*ubuntu.*verify.*publish")
        lines = text.splitlines()
        for number, (start, end) in enumerate(zip(lines[::2], lines[1::2], strict=True), 1):
            self.assertTrue(start.startswith(f"#{number} ["), start)
            self.assertRegex(end, rf"^#{number} DONE \d+\.\ds$")

    def test_only_a_preexisting_verified_parent_or_identical_output_is_reused(self):
        with redirect_stderr(io.StringIO()) as first:
            self.assertEqual(self.build("codex"), 0)
        text = first.getvalue()
        self.assertNotIn("REUSED", text)
        self.assertLess(text.index("build ubuntu"), text.index("build codex"))
        with redirect_stderr(io.StringIO()) as refresh:
            self.assertEqual(self.build("codex"), 0)
        self.assertRegex(refresh.getvalue(), r"parent ubuntu.*\n#\d+ .*REUSED")
        self.assertEqual(refresh.getvalue().count("REUSED"), 1)
        original = self.tags[0][0]
        self.on_build = lambda stage: self.tag(original, stage)
        with redirect_stderr(io.StringIO()) as same:
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertRegex(same.getvalue(), r"(?s)build ubuntu.*verify.*REUSED")
        self.assertNotIn("publish", same.getvalue())
        self.assertNotIn("CACHED", same.getvalue())

    def test_refresh_thread_unavailable_still_reports_the_result(self):
        with (redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
              patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread"))):
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertIn("FINISHED", errors.getvalue())
        self.assertEqual(len(self.tags), 1)

    def test_interruption_during_first_terminal_write_preserves_signal_status(self):
        def interrupt(value):
            errors.write = write
            raise SystemExit(143)

        with redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True):
            write, errors.write = errors.write, interrupt
            with self.assertRaises(SystemExit) as failure:
                self.build("ubuntu")
        self.assertEqual(failure.exception.code, 143)

    def test_broken_progress_does_not_stop_the_build_or_mask_its_error(self):
        for terminal in (False, True, BrokenPipeError):
            with (self.subTest(terminal=terminal), redirect_stderr(io.StringIO()) as errors,
                  patch.object(errors, "isatty", side_effect=repeat(terminal)),
                  patch.object(errors, "write", side_effect=BrokenPipeError)):
                self.build_status = 0
                self.assertEqual(self.build("ubuntu"), 0)
                self.build_status = 17
                with self.assertRaises(SystemExit) as failure:
                    self.build("ubuntu")
                self.assertEqual(failure.exception.code, 17)
        self.assertEqual(len(self.builds), 6)

    def test_failure_closes_only_the_active_step_and_preserves_status(self):
        for phase in ("check", "build", "verify", "publish"):
            self.inspect_result = (1, b"", b"private-marker") if phase == "check" else None
            self.build_status = 17 if phase == "build" else 0
            self.on_build = lambda stage: self.images.pop(stage) if phase == "verify" else None
            self.on_tag = lambda source, target: 19
            with (self.subTest(phase=phase), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as failure):
                self.build("ubuntu")
            if phase in ("build", "publish"):
                self.assertEqual(failure.exception.code, 17 if phase == "build" else 19)
            self.assertNotIn("private-marker", errors.getvalue())
            self.assertRegex(errors.getvalue(), rf"#(\d+) \[\w+\].*{phase}.*\n#\1 ERROR \d+\.\ds\n$")
