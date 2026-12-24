from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from rich.console import Console
from rich.text import Text

import sbx
from sbx.terminal import print_table


class ImageTableTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        container = self.home / "container"
        container.write_text(
            '#!/bin/sh\n[ "$*" = "image list --format json" ] || exit 1\n'
            """printf '[{"configuration":{"name":"sbx/ubuntu:latest"}}]'\n"""
        )
        container.chmod(0o755)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.home), "PATH": str(self.home), "TERM": "xterm", "COLUMNS": "80",
        }, clear=True))
        self.enterContext(patch("sys.argv", ["sbx", "images"]))

    def images(self, *, is_terminal=True):
        with redirect_stdout(io.StringIO()) as output, patch.object(output, "isatty", return_value=is_terminal):
            self.assertEqual(sbx.main(), 0)
        return output.getvalue()

    def test_redirected_images_keep_plain_columns_even_with_forced_color(self):
        os.environ["FORCE_COLOR"] = "1"
        self.assertEqual(self.images(is_terminal=False), (
            "NAME    SOURCE    STATUS\n"
            "ubuntu  packaged  built\n"
            "claude  packaged  not built\n"
            "codex   packaged  not built\n"
        ))

    def test_terminal_colors_distinguish_image_statuses(self):
        table = Text.from_ansi(self.images())
        colors = [table.get_style_at_offset(Console(), table.plain.index(status)).color
                  for status in ("built", "not built")]
        self.assertNotIn(None, colors)
        self.assertNotEqual(*colors)

    def test_narrow_terminal_wraps_a_maximum_length_name_without_losing_its_status(self):
        name = "a" * 63
        image = self.home / ".sandbox/images" / name
        image.mkdir(parents=True)
        (image / "Containerfile").write_text("FROM ubuntu:24.04\n")
        os.environ["COLUMNS"] = "32"
        lines = Text.from_ansi(self.images()).plain.splitlines()
        self.assertLessEqual(max(map(len, lines)), 32)
        self.assertEqual(lines[4].split(maxsplit=2)[1:], ["user", "not built"])
        self.assertEqual("".join(line.split()[0] for line in lines[4:]), name)

    def test_no_color_keeps_the_table_without_escape_sequences(self):
        plain = Text.from_ansi(self.images()).plain
        os.environ["NO_COLOR"] = "1"
        self.assertEqual(self.images().splitlines(), plain.splitlines())

    def test_terminal_has_bold_headers_aligned_over_borderless_rows(self):
        table = Text.from_ansi(self.images())
        header, *rows = table.plain.splitlines()
        self.assertEqual(header.split(), ["NAME", "SOURCE", "STATUS"])
        for label in header.split():
            self.assertTrue(table.get_style_at_offset(Console(), header.index(label)).bold, label)
        for row, name in zip(rows, ("ubuntu", "claude", "codex"), strict=True):
            self.assertEqual(row.split(maxsplit=2)[:2], [name, "packaged"])
            self.assertEqual(row.index("packaged"), header.index("SOURCE"))
            self.assertEqual(row.index("built" if name == "ubuntu" else "not built"), header.index("STATUS"))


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
                for name in ["ubuntu", "claude", "codex"]:
                    with self.subTest(name=name):
                        path = f"sbx/image/builtin/{name}/Containerfile"
                        definition = package.read(path)
                        self.assertTrue(definition.strip())
                        self.assertEqual(definition, (project / "src" / path).read_bytes())
                        with archive.extractfile(f"{prefix}/src/{path}") as member:
                            self.assertEqual(member.read(), definition)
