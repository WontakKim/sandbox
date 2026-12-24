from collections.abc import Iterable
import os

from rich.console import Console
from rich.table import Table
from rich.text import Text


def escape_controls(value: str) -> str:
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in value)


def print_table(
    headers: tuple[str, ...], rows: Iterable[tuple[str, ...]], *, status_colors: dict[str, str],
    right_align: tuple[str, ...] = (),
) -> None:
    table = Table(box=None, pad_edge=False, header_style="bold")
    for header in headers:
        table.add_column(Text(escape_controls(header)), overflow="fold",
                         justify="right" if header in right_align else "left")
    for row in rows:
        cells = []
        for header, value in zip(headers, row, strict=True):
            style = status_colors.get(value, "") if header == "STATUS" else ""
            cells.append(Text(escape_controls(value), style=style))
        table.add_row(*cells)
    Console(color_system=None if "NO_COLOR" in os.environ else "auto").print(table)
