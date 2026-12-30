from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from rich.color import Color
from rich.console import Console
from rich.text import Text

import sbx
from sbx.image.definitions import load_builtin
from sbx.image.generations import begin_publication, image_identity, record_current
from sbx.state import state_lock
from sbx.terminal import print_table
from image_fixture import image as inspected_image


LINUX_ARM64 = {"os": "linux", "architecture": "arm64"}


def image(tag, *variants):
    return {"configuration": {"name": tag}, "variants": list(variants)}


class ImageTableTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        container = self.home / "container"
        self.listing = [{"configuration": {"name": "sbx/ubuntu:latest"}}]
        container.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/calls"\n'
            '[ "$*" = "image list --format json" ] || exit 1\n'
            'printf "%s" "$LISTING"\n'
        )
        container.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": str(self.home), "TERM": "xterm", "COLUMNS": "80",
        }, clear=True))
        self.enterContext(patch("sys.argv", ["sbx", "images"]))

    def images(self, *, is_terminal=True, status=0):
        os.environ["LISTING"] = json.dumps(self.listing)
        with redirect_stdout(io.StringIO()) as output, patch.object(output, "isatty", return_value=is_terminal):
            self.assertEqual(sbx.main(), status)
        if (self.home / "container").exists():
            calls = self.home / "calls"
            self.assertEqual(calls.read_text().splitlines(), ["image", "list", "--format", "json"])
            calls.unlink()
        return output.getvalue()

    def test_inventory_observes_build_lock_without_creating_image_state(self):
        state = self.home / ".sbx/state"
        state.mkdir(mode=0o700, parents=True)
        locks = state / "locks"
        locks.mkdir(mode=0o700)
        lock = locks / "building-ubuntu.lock"
        lock.touch(mode=0o600)
        with lock.open() as builder:
            fcntl.flock(builder, fcntl.LOCK_EX)
            self.assertRegex(self.images(is_terminal=False), r"ubuntu +builtin +building")
        self.assertEqual(list(state.iterdir()), [locks])
        self.assertEqual(list(locks.iterdir()), [lock])

    def test_inventory_rejects_redirected_or_exposed_image_state(self):
        state = self.home / ".sbx/state"
        state.mkdir(mode=0o700, parents=True)
        images = state / "images"
        target = self.home / "outside"
        target.mkdir(mode=0o700)
        images.symlink_to(target)
        with redirect_stderr(io.StringIO()) as errors:
            self.images(status=1)
            self.assertIn("cannot list image records", errors.getvalue())
            images.unlink()
            images.mkdir()
            images.chmod(0o750)
            self.images(status=1)
        self.assertEqual(list(target.iterdir()), [])

    def test_redirected_images_keep_plain_columns_even_with_forced_color(self):
        os.environ["FORCE_COLOR"] = "1"
        self.assertEqual(self.images(is_terminal=False), (
            "IMAGE   SOURCE   STATUS\n"
            "ubuntu  builtin  unknown\n"
            "claude  builtin  not built\n"
            "codex   builtin  not built\n"
            "pi      builtin  not built\n"
        ))

    def test_terminal_aligns_decimal_sizes_for_the_local_linux_arm64_variant(self):
        other = {"platform": {"os": "linux", "architecture": "amd64"}, "size": 999_000}
        self.listing = [
            image("docker.io/sbx/codex:latest", {"platform": LINUX_ARM64, "size": 2_500_000_000}),
            image("sbx/ubuntu:latest", other, {"platform": LINUX_ARM64, "size": 1_500}),
            image("sbx/claude:latest", {"platform": {**LINUX_ARM64, "variant": "v8"}, "size": 125_500_000}),
            image("sbx/pi:latest", {"platform": LINUX_ARM64, "size": 58_900_000}),
            image("sbx/ubuntu:other", {"platform": LINUX_ARM64, "size": 900_000}),
        ]
        header, *rows = Text.from_ansi(self.images()).plain.splitlines()
        for row, size in zip(rows, ("1.5 KB", "125.5 MB", "2.5 GB", "58.9 MB"), strict=True):
            self.assertIn(size, row)
            self.assertEqual(row.index(size) + len(size), header.index("SIZE") + len("SIZE"))
            self.assertEqual(row.split()[-1], "?")

    def test_terminal_shows_elapsed_time_from_config_even_when_size_is_invalid(self):
        os.environ["NO_COLOR"] = "1"
        for minutes, size, expected in (
            (0, None, "Just now"), (1, False, "1 minute ago"), (15, -7, "15 minutes ago"),
            (60, "5000", "1 hour ago"), (120, 1.5, "2 hours ago"),
            (1440, 10**400, "1 day ago"), (4320, "\x1b[2J", "3 days ago"),
        ):
            with self.subTest(minutes=minutes):
                created = datetime.now(UTC) - timedelta(minutes=minutes, seconds=15)
                timestamp = created.strftime("%Y-%m-%dT%H:%M:%S.117942422Z")
                if minutes == 120:
                    timestamp = created.astimezone(timezone(timedelta(hours=9))).isoformat()
                self.listing = [image("sbx/ubuntu:latest", {
                    "platform": LINUX_ARM64, "size": size, "config": {"created": timestamp},
                })]
                header, row, *_ = self.images().splitlines()
                self.assertEqual(row.split(maxsplit=4), ["ubuntu", "builtin", "unknown", "?", expected])
                self.assertEqual(row.index(expected), header.index("CREATED"))

    def test_terminal_does_not_invent_a_creation_time_or_hide_a_valid_size(self):
        os.environ["NO_COLOR"] = "1"
        for config in (None, [], {}, {"created": 42}, {"created": "\x1b[2J"},
                       {"created": "2020-01-01T00:00:00"}, {"created": "9999-01-01T00:00:00Z"},
                       {"created": "2020-02-31T00:00:00Z"}, {"created": "2020-01-01T00Z"}):
            with self.subTest(config=config):
                self.listing = [image("sbx/ubuntu:latest", {
                    "platform": LINUX_ARM64, "size": 1_500, "config": config,
                })]
                row = self.images().splitlines()[1]
                self.assertEqual(row.split()[2:], ["unknown", "1.5", "KB", "?"])

    def test_ambiguous_or_malformed_metadata_does_not_lose_a_local_tag(self):
        variant = {"platform": LINUX_ARM64, "size": 1_500}
        self.listing = [
            image("sbx/ubuntu:latest", variant, {**variant, "size": 42_000}),
            image("sbx/claude:latest", {**variant, "size": 12_000}),
            image("docker.io/sbx/claude:latest", variant),
            image("sbx/codex:latest", None, {"platform": "linux/arm64"},
                  {**variant, "platform": {**LINUX_ARM64, "variant": "v9"}}),
            image("sbx/pi:latest"),
        ]
        rows = Text.from_ansi(self.images()).plain.splitlines()[1:]
        self.assertEqual([row.split()[2:] for row in rows], [["unknown", "?", "?"]] * 4)

    def test_terminal_colors_distinguish_image_statuses(self):
        table = Text.from_ansi(self.images())
        unverified = table.get_style_at_offset(Console(), table.plain.index("unknown"))
        absent = table.get_style_at_offset(Console(), table.plain.index("not built"))
        self.assertEqual(unverified.color.number, Color.parse("yellow").number)
        self.assertTrue(absent.dim)
        self.assertIsNone(absent.color)
        stage = "sbx/ubuntu:" + "a" * 32
        self.listing = [inspected_image(stage), inspected_image("sbx/ubuntu:latest")]
        generation = {"stage": stage, "identity": image_identity(self.listing[0], stage, "ubuntu")}
        inputs = load_builtin("ubuntu").build_identity("ubuntu", None)
        for value, status, color in ((inputs, "ready", "green"), ("b" * 64, "outdated", "red")):
            with state_lock("images") as state:
                record_current(state, "ubuntu", generation, value)
            table = Text.from_ansi(self.images())
            style = table.get_style_at_offset(Console(), table.plain.index(status))
            self.assertEqual(style.color.number, Color.parse(color).number)

    def test_terminal_preserves_record_statuses_and_failed_lookups(self):
        ubuntu = "sbx/ubuntu:" + "a" * 32
        claude = "sbx/claude:" + "b" * 32
        refresh = "sbx/ubuntu:" + "c" * 32
        parent = image_identity(inspected_image(ubuntu), ubuntu, "ubuntu")
        agent = inspected_image(claude, 2)
        config = agent["variants"][0]["config"]
        config["rootfs"]["diff_ids"] = parent["layers"] + ["sha256:" + "e" * 64]
        config["config"]["Cmd"] = ["claude"]
        with state_lock("images") as state:
            record_current(state, "claude", {"stage": claude, "identity": image_identity(agent, claude, "claude")},
                           "a" * 64)
            begin_publication(state, "ubuntu", {"stage": ubuntu, "identity": parent}, refresh,
                              image_identity(inspected_image(refresh, 3), refresh, "ubuntu"), "b" * 64)
        table = Text.from_ansi(self.images())
        self.assertEqual([row.split()[2] for row in table.plain.splitlines()[1:3]], ["unknown", "unknown"])
        (self.home / "container").unlink()
        with redirect_stderr(io.StringIO()) as errors:
            table = Text.from_ansi(self.images())
        self.assertIn("warning", errors.getvalue())
        style = table.get_style_at_offset(Console(), table.plain.index("unknown"))
        self.assertEqual(style.color.number, Color.parse("yellow").number)
        self.assertEqual([row.split()[2:] for row in table.plain.splitlines()[1:]], [
            ["unknown", "?", "?"], ["unknown", "?", "?"], ["unknown", "?", "?"], ["unknown", "?", "?"],
        ])

    def test_invalid_inventory_entries_and_directories_are_errors_not_warnings(self):
        root = self.home / ".sbx"
        (root / "images/[red]").mkdir(parents=True)
        state = root / "state"
        state.mkdir(mode=0o700)
        (state / "images").mkdir(mode=0o700)
        record = state / "images" / "image-ubuntu.json"
        record.write_text("{}")
        record.chmod(0o600)
        os.environ["NO_COLOR"] = "1"
        for problem, expected in (
            ("entries", ("invalid global image '[red]'", "cannot read image record 'ubuntu'")),
            ("directories", ("cannot list global images", "cannot list image records")),
        ):
            if problem == "directories":
                root.rename(self.home / "retired")
                root.touch()
            with (self.subTest(problem=problem), redirect_stderr(io.StringIO()) as errors,
                  patch.object(errors, "isatty", return_value=True)):
                self.assertIn("ubuntu", self.images(status=1))
                for line, cause in zip(errors.getvalue().splitlines(), expected, strict=True):
                    with self.subTest(cause=cause):
                        self.assertTrue(line.startswith(f"ERROR: {cause}: "), line)

    def test_lookup_warning_follows_stderr_and_keeps_container_errors_literal(self):
        detail = "[red]offline[/red]\n\x1b[2Jretry"
        result = subprocess.CompletedProcess([], 1, b"", detail.encode())
        with (patch("subprocess.run", return_value=result), redirect_stdout(io.StringIO()) as output,
              redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True)):
            self.assertEqual(sbx.main(), 0)
        self.assertNotIn("\x1b", output.getvalue())
        self.assertIn("unknown", output.getvalue())
        warning = Text.from_ansi(errors.getvalue())
        self.assertEqual(warning.plain.splitlines(), [
            r"WARNING: cannot list local Container images: [red]offline[/red]\n\x1b[2Jretry",
        ])
        style = warning.get_style_at_offset(Console(), 0)
        self.assertTrue(style.bold)
        self.assertEqual(style.color.number, Color.parse("yellow").number)
        self.assertIsNone(warning.get_style_at_offset(Console(), warning.plain.index("offline")).color)

    def test_lookup_warning_cannot_replace_the_result_on_a_disconnected_pipe(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        os.close(reader)
        (self.home / "container").unlink()
        result = subprocess.run([sys.executable, "-I", "-c", "import sys, sbx; sys.exit(sbx.main())", "images"],
                                stdout=subprocess.PIPE, stderr=writer, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"unknown", result.stdout)

    def test_terminal_wraps_a_maximum_length_name_without_losing_its_status(self):
        name = "a" * 63
        definition = self.home / ".sbx/images" / name
        definition.mkdir(parents=True)
        (definition / "Containerfile").write_text("FROM ubuntu:24.04\n")
        created = datetime.now(UTC) - timedelta(minutes=15, seconds=15)
        self.listing = [image("sbx/ubuntu:latest", {
            "platform": LINUX_ARM64, "size": 123_500_000, "config": {"created": created.isoformat()},
        })]
        for width in (32, 80):
            with self.subTest(width=width):
                os.environ["COLUMNS"] = str(width)
                lines = Text.from_ansi(self.images()).plain.splitlines()
                self.assertLessEqual(max(map(len, lines)), width)
                self.assertEqual("".join(line.split()[0] for line in lines[5:]), name)
                if width == 32:
                    self.assertEqual(lines[0].split(), ["IMAGE", "SOURCE", "STATUS"])
                    self.assertEqual(lines[5].split(maxsplit=2)[1:], ["global", "not built"])
                else:
                    self.assertIn("123.5 MB", lines[1])
                    self.assertIn("15 minutes ago", lines[1])
                    self.assertEqual(lines[5].split()[1:], ["global", "not", "built", "-", "-"])

    def test_no_color_keeps_the_table_without_escape_sequences(self):
        plain = Text.from_ansi(self.images()).plain
        os.environ["NO_COLOR"] = "1"
        self.assertEqual(self.images().splitlines(), plain.splitlines())

    def test_terminal_has_bold_headers_aligned_over_borderless_rows(self):
        table = Text.from_ansi(self.images())
        header, *rows = table.plain.splitlines()
        self.assertEqual(header.split(), ["IMAGE", "SOURCE", "STATUS", "SIZE", "CREATED"])
        for label in header.split():
            self.assertTrue(table.get_style_at_offset(Console(), header.index(label)).bold, label)
        for row, name in zip(rows, ("ubuntu", "claude", "codex", "pi"), strict=True):
            self.assertEqual(row.split(maxsplit=2)[:2], [name, "builtin"])
            self.assertEqual(row.index("builtin"), header.index("SOURCE"))
            self.assertEqual(row.index("unknown" if name == "ubuntu" else "not built"), header.index("STATUS"))
            placeholder = "?" if name == "ubuntu" else "-"
            self.assertEqual(row.split()[-2:], [placeholder, placeholder])
            self.assertEqual(row.index(placeholder), header.index("SIZE") + len("SIZE") - 1)
            self.assertEqual(row.rindex(placeholder), header.index("CREATED"))


class TerminalTableTests(unittest.TestCase):
    def render(self, value, **environment):
        with (redirect_stdout(io.StringIO()) as output, patch.object(output, "isatty", return_value=True),
              patch.dict(os.environ, {"TERM": "xterm", "COLUMNS": "100", **environment}, clear=True)):
            print_table(("NAME", "STATUS"), [(value, "built")], status_colors={"built": "green"})
        return output.getvalue().split("\n", 1)[1]

    def test_controls_cannot_move_the_cursor_or_forge_another_row(self):
        row = self.render("left\x1b[2J\r\n\t\x9b\u202eright", NO_COLOR="1")
        self.assertTrue(row.removesuffix("\n").isprintable())
        self.assertIn("left", row)
        self.assertIn("right", row)

    def test_data_is_literal_and_unstyled_outside_the_status_column(self):
        for value in ("[red]x[/red] :rocket: 123", "built"):
            with self.subTest(value=value):
                self.assertTrue(self.render(value).startswith(value))


class ImagePackagingTests(unittest.TestCase):
    def test_distributions_include_builtin_definitions(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            subprocess.run(
                ["uv", "build", "--offline", "--out-dir", output], cwd=project, check=True,
            )
            source, = output.glob("*.tar.gz")
            wheel, = output.glob("*.whl")
            prefix = source.name.removesuffix(".tar.gz")
            with tarfile.open(source) as archive, zipfile.ZipFile(wheel) as package:
                for name in ["ubuntu", "claude", "codex", "pi"]:
                    with self.subTest(name=name):
                        path = f"sbx/image/builtin/{name}/Containerfile"
                        definition = package.read(path)
                        self.assertTrue(definition.strip())
                        self.assertEqual(definition, (project / "src" / path).read_bytes())
                        with archive.extractfile(f"{prefix}/src/{path}") as member:
                            self.assertEqual(member.read(), definition)
