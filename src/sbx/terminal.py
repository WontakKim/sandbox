from collections.abc import Iterable
from io import StringIO
import os
import sys

from rich.console import Console
from rich.table import Table
from rich.text import Text


def escape_controls(value: str) -> str:
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in value)


def print_table(
    headers: tuple[str, ...], rows: Iterable[tuple[str, ...]], *, status_colors: dict[str, str],
    right_align: tuple[str, ...] = (), stack_below: int = 0, stderr: bool = False,
    width: int | None = None,
) -> None:
    # Deliver previews directly: Rich's broken-pipe handler redirects process stdout.
    preview = StringIO() if stderr else None
    console = Console(file=preview, width=width, force_terminal=(sys.stderr if stderr else sys.stdout).isatty(),
                      color_system=None if "NO_COLOR" in os.environ else "auto")
    is_stacked = console.width < stack_below
    table = Table(box=None, pad_edge=False, header_style="bold")
    for header in headers:
        table.add_column(Text(escape_controls(header)), overflow="fold", no_wrap=header in ("ID", "STATE"),
                         justify="right" if header in right_align else "left")
    for index, row in enumerate(rows):
        cells = []
        for header, value in zip(headers, row, strict=True):
            if header == "NOTES":
                cells.append(Text(" ").join(Text(escape_controls(note), style=status_colors.get(note, ""))
                                            for note in value.split(" ")))
            else:
                style = status_colors.get(value, "") if header in ("STATUS", "STATE") else ""
                cells.append(Text(escape_controls(value), style=style))
        if is_stacked:
            if index:
                console.print()
            for header, cell in zip(headers, cells):
                label = escape_controls(header).ljust(max(map(len, headers)) + 1)
                # Leave wrapping to the terminal for IDs longer than the screen so they stay copyable.
                console.print(Text.assemble((label, "bold"), cell), soft_wrap=header in ("ID", "PROCESS ID"))
        else:
            table.add_row(*cells)
    if not is_stacked:
        console.print(table)
    if preview is not None:
        text = preview.getvalue()
        if not text or sys.stderr.write(text) != len(text):
            raise OSError("could not display the confirmation preview")
        sys.stderr.flush()
