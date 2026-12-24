from contextlib import suppress
from io import StringIO
import os
import sys
from threading import Event, Lock, Thread
from time import monotonic

from rich.console import Console
from rich.text import Text

from .terminal import escape_controls


def format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(int(seconds), 60)
    return f"{minutes}m {remainder}s"


class Progress:
    """Sequential steps end at the next step or when the operation exits."""

    def __init__(self, title: str, *, plain: bool = False):
        self.title = escape_controls(title)
        self.file = sys.stderr
        self.console = None
        is_terminal = False
        with suppress(OSError, ValueError):
            is_terminal = self.file is not None and self.file.isatty()
        if is_terminal:
            # Rich treats broken output as a request to exit. Only render into memory.
            self.console = Console(file=StringIO(), force_terminal=True,
                                   color_system=None if "NO_COLOR" in os.environ else "auto")
            self.stop = Event()
            self.timer = Thread(target=self._refresh, daemon=True)
        elif not plain:
            self.file = None
        self.lock = Lock()
        self.number = 0
        self.rows: list[Text] = []

    def _write(self, line: str) -> None:
        if self.file is None:
            return
        try:
            if self.file is sys.__stderr__:
                # Buffered retries on a broken pipe can replace the build exit code with 120.
                os.write(self.file.fileno(), line.encode())
            else:
                self.file.write(line)
                self.file.flush()
        except (OSError, ValueError):
            self.file = None

    def __enter__(self):
        self.started = monotonic()
        return self

    def step(self, label: str) -> None:
        with self.lock:
            self._finish()
            self.since = monotonic()
            self.label = escape_controls(label)
            self.is_reused = False
            self.number += 1
            if not self.console:
                self._write(f"#{self.number} {self.label}\n")
                return
            self._show()
            if self.number == 1 and self.file:
                # Step transitions still render if a periodic refresh thread is unavailable.
                with suppress(RuntimeError):
                    self.timer.start()

    def _refresh(self) -> None:
        while not self.stop.wait(0.25):
            with self.lock:
                self._show()

    def _header(self, now: float, done: int) -> Text:
        return Text.assemble((f"[+] {self.title}", "bold cyan"), (f" {format_duration(now - self.started)}", "dim"),
                             f" ({done}/{self.number})")

    def _show(self) -> None:
        # Refresh only the current line: moving up could erase inherited helper diagnostics.
        now = monotonic()
        frame = self._header(now, self.number - 1)
        frame.append(f" => {self.label} ")
        frame.append(format_duration(now - self.since), "dim")
        frame.truncate(self.console.width, overflow="ellipsis", pad=True)
        with self.console.capture() as output:
            self.console.print(frame, end="")
        self._write("\r" + output.get())

    def reused(self) -> None:
        self.is_reused = True

    def _finish(self, failure: str = "") -> None:
        if not self.number:
            return
        duration = format_duration(monotonic() - self.since)
        note = " (REUSED)" if self.is_reused and not failure else ""
        if not self.console:
            status = "ERROR" if failure else "DONE"
            self._write(f"#{self.number} {status} {duration}{note}\n")
            return
        row = Text.assemble(f" => {self.label}", (note, "dim"))
        if failure:
            row.append(f" {failure}", "bold red")
        row.append(" " * max(1, self.console.width - row.cell_len - len(duration)) + duration, "dim")
        self.rows.append(row)

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self.console:
            self.stop.set()
            if self.timer.is_alive():
                self.timer.join()
        failure = "ERROR" if exc_type else ""
        if isinstance(exc, KeyboardInterrupt) or isinstance(exc, SystemExit) and exc.code in (129, 130, 143):
            failure = "CANCELED"
        self._finish(failure)
        if self.console and self.number:
            header = self._header(monotonic(), self.number - bool(failure))
            header.append(f" {failure or 'FINISHED'}", "bold red" if failure else "bold green")
            header.pad_right(max(0, self.console.width - header.cell_len))
            with self.console.capture() as receipt:
                self.console.print(header, *self.rows, sep="\n", overflow="fold")
            self._write("\r" + receipt.get())
