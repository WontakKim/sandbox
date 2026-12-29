from contextlib import suppress
from io import StringIO
import os
import sys
from threading import Event, Lock, Thread
from time import monotonic

from rich.console import Console
from rich.text import Text

from .diagnostics import is_terminal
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
            self._start(label)

    def _start(self, label: str) -> None:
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
        self._append_row(row, duration)

    def _append_row(self, row: Text, duration: str) -> None:
        row.append(" " * max(1, self.console.width - row.cell_len - len(duration)) + duration, "dim")
        self.rows.append(row)

    def _receipt(self, failure: str) -> None:
        header = self._header(monotonic(), self.number - bool(failure))
        header.append(f" {failure or 'FINISHED'}", "bold red" if failure else "bold green")
        self._print_receipt(header)

    def _print_receipt(self, header: Text) -> None:
        header.pad_right(max(0, self.console.width - header.cell_len))
        with self.console.capture() as receipt:
            self.console.print(header, *self.rows, sep="\n", overflow="fold")
        self._write("\r" + receipt.get())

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
            self._receipt(failure)


class Lifecycle(Progress):
    def __init__(
        self, title: str, *, is_ephemeral: bool = False, has_ports: bool = False, reverse: list[int] | None = None,
    ):
        super().__init__(title)
        self.has_ports = has_ports
        self.reverse = reverse or []
        self.is_ephemeral = is_ephemeral
        self.has_failed = False

    def clear_for_guest(self) -> None:
        if os.environ.get("TERM") == "dumb" or not all(map(is_terminal, (sys.stdin, sys.stdout, self.file))):
            return
        self._write("\x1b[2J\x1b[H")

    def resume(self) -> None:
        # The guest may have left an unterminated line on the same terminal.
        self._write("\n")

    def operation(self, resource: str, action: str, result: str) -> None:
        if not self.console:
            return
        with self.lock:
            self._finish()
            self.resource = escape_controls(resource)
            self.result = result
            self._start(f"{resource} {action}")

    def _header(self, now: float, done: int) -> Text:
        suffix = " (ephemeral)" if self.is_ephemeral else ""
        return Text(f"[+] {self.title} {done}/{self.number}{suffix}", style="bold cyan")

    def _receipt(self, failure: str) -> None:
        if not self.has_failed:
            for port in self.reverse:
                self.rows.append(Text.assemble((" ✔ ", "green"), f"Reverse  host.sbx:{port}", (" Allowed", "green")))
            self.number = len(self.rows)
        # Stop the timer at admission, but count ports only once the monitor has started.
        if self.has_failed or not self.has_ports:
            self._print_receipt(self._header(monotonic(), self.number - self.has_failed))

    def monitoring(self, ports: list[int]) -> None:
        if not self.console:
            return
        for port in ports:
            self.rows.append(Text.assemble((" ✔ ", "green"), f"Port     127.0.0.1:{port}", (" Monitoring", "green")))
        completed = len(self.rows)
        if not ports:
            self.rows.append(Text.assemble((" ✘ ", "red"), "Port     monitor", (" Failed", "red")))
        self.number = len(self.rows)
        self._print_receipt(self._header(monotonic(), completed))

    def _finish(self, failure: str = "") -> None:
        if not self.number:
            return
        self.has_failed = self.has_failed or bool(failure)
        symbol, status, style = ("✘", "Failed", "red") if self.has_failed else ("✔", self.result, "green")
        row = Text.assemble((f" {symbol} ", style), self.resource, (f" {status}", style))
        self._append_row(row, format_duration(monotonic() - self.since))
