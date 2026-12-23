from contextlib import suppress
import os
from pathlib import Path
import signal
import subprocess
import termios


def check_status(status: int) -> None:
    if status:
        raise SystemExit(128 - status if status < 0 else status)


def on_termination(signum: int, frame) -> None:
    raise SystemExit(128 + signum)


def install_signal_handlers() -> None:
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, on_termination)


def read_terminal() -> tuple[list | None, bool]:
    try:
        terminal = termios.tcgetattr(0) if os.isatty(0) else None
        return terminal, os.get_blocking(0)
    except (termios.error, OSError) as error:
        raise SystemExit(f"sbx: cannot read terminal settings: {error}") from None


def restore_terminal(terminal: list | None, is_blocking: bool) -> bool:
    errors = []
    try:
        os.set_blocking(0, is_blocking)
    except OSError as error:
        errors.append(error)
    if terminal is not None:
        try:
            termios.tcsetattr(0, termios.TCSAFLUSH, terminal)
        except termios.error as error:
            errors.append(error)
    for error in errors:
        # Buffered stderr can fail at shutdown and replace the signal exit with 120.
        with suppress(OSError):
            os.write(2, f"sbx: cannot restore terminal: {error}\n".encode())
    return not errors


def run_interactive(command: list, workspace: Path, settings: tuple[list | None, bool]) -> int:
    try:
        code = subprocess.run(command, cwd=workspace).returncode
    finally:
        is_restored = restore_terminal(*settings)
    if code < 0:
        raise SystemExit(128 - code)
    if code == 0 and not is_restored:
        return 1
    return code
