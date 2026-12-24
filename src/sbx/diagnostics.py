from contextlib import suppress
from io import StringIO
import os
import sys
from typing import TextIO

from rich.console import Console
from rich.text import Text

from .terminal import escape_controls


class DiagnosticError(SystemExit):
    def __init__(self, message: str, *, terminal: str) -> None:
        super().__init__(f"sbx: {message}")
        self.terminal = terminal


def is_terminal(stream: TextIO | None) -> bool:
    try:
        return stream is not None and not stream.closed and stream.isatty()
    except (OSError, ValueError):
        return False


def format_diagnostic(message: str | SystemExit, *, is_warning: bool = False) -> str:
    if not is_terminal(sys.stderr):
        return str(message)
    label = ("WARNING:", "bold yellow") if is_warning else ("ERROR:", "bold red")
    detail = message.terminal if isinstance(message, DiagnosticError) else str(message).removeprefix("sbx: ")
    if is_warning:
        detail = detail.removeprefix("warning: ")
    detail = detail.removeprefix(label[0] + " ")
    text = Text.assemble(label, " ", escape_controls(detail))
    output = StringIO()
    console = Console(file=output, force_terminal=True, color_system=None if "NO_COLOR" in os.environ else "auto")
    console.print(text, end="", soft_wrap=True)
    return output.getvalue()


def write_stderr(text: str, *, should_flush: bool = False) -> None:
    stream = sys.stderr
    if stream is None:
        return
    with suppress(OSError, ValueError):
        if stream is sys.__stderr__:
            # Buffered retries on a broken pipe can replace the original exit status with 120.
            os.write(stream.fileno(), text.encode(stream.encoding, stream.errors))
        else:
            stream.write(text)
            if should_flush:
                stream.flush()


def write_diagnostic(message: str, *, is_warning: bool = False, start_new_line: bool = False) -> None:
    with suppress(OSError, ValueError):
        line = format_diagnostic(message, is_warning=is_warning) + "\n"
        if start_new_line and is_terminal(sys.stderr):
            line = "\n" + line
        write_stderr(line, should_flush=True)
