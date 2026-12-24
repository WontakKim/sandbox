import os
from pathlib import Path
import select
import shutil
import subprocess
import threading
import time

from ..diagnostics import DiagnosticError


def network_executable() -> Path:
    executable = shutil.which("sbx-network")
    if not executable:
        raise DiagnosticError(
            "install sbx-network and sbx-network-guest",
            terminal="sbx-network not found on PATH. Install it alongside sbx-network-guest.",
        )
    return Path(executable).absolute()


def start_network(executable: Path, container: Path, name: str, *, errors: int = subprocess.DEVNULL) -> subprocess.Popen:
    helper = subprocess.Popen(
        [executable, container, name], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=errors, start_new_session=True,
    )
    try:
        # Allow for the helper's 30-second TAP handshake, even if the reply is split.
        deadline = time.monotonic() + 35
        reply = b""
        with helper.stdout as ready:
            while reply != b"READY\n":
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([ready], [], [], remaining)[0]:
                    raise DiagnosticError(
                        f"sbx-network timed out for {name}",
                        terminal=f"network gateway timed out for {name}: no READY from sbx-network. "
                                 "Check that sbx-network-guest is installed beside it.",
                    )
                data = os.read(ready.fileno(), 7)
                reply += data
                if not data or not b"READY\n".startswith(reply):
                    raise SystemExit(f"sbx: sbx-network not ready for {name}")
        # A helper that exits as it writes READY has not established a gateway.
        try:
            helper.wait(timeout=0.05)
        except subprocess.TimeoutExpired:
            # The gateway exits with the VM, which may outlive this launcher.
            threading.Thread(target=helper.wait, daemon=True).start()
            return helper
        raise SystemExit(f"sbx: sbx-network exited for {name}")
    except (OSError, SystemExit):
        helper.kill()
        helper.wait()
        raise
