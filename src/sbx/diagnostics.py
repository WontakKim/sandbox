import os
import sys

from rich.console import Console
from rich.text import Text

from .terminal import escape_controls


class DiagnosticError(SystemExit):
    def __init__(self, message: str, *, terminal: str) -> None:
        super().__init__(f"sbx: {message}")
        self.terminal = terminal


def format_diagnostic(message: str | SystemExit, *, is_warning: bool = False) -> str:
    if sys.stderr is None or sys.stderr.closed or not sys.stderr.isatty():
        return str(message)
    label = ("WARNING:", "bold yellow") if is_warning else ("ERROR:", "bold red")
    detail = message.terminal if isinstance(message, DiagnosticError) else str(message).removeprefix("sbx: ")
    text = Text.assemble(label, " ", escape_controls(detail))
    console = Console(stderr=True, color_system=None if "NO_COLOR" in os.environ else "auto")
    with console.capture() as output:
        console.print(text, end="", soft_wrap=True)
    return output.get()
