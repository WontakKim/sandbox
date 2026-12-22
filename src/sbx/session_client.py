from contextlib import suppress
import os
from pathlib import Path
import re
import subprocess
import termios

from .build import check_status
from .publish import publish_ports


# Container also returns 1 for transport failures. The observer alone returns
# zero, after publishing the child's eight-bit status on the guest disk.
OBSERVER = r'''nonce=$1; shift
folder=/tmp/result-$nonce
/bin/mkdir -m 700 -- "$folder" || exit 121
trap : INT
"$@"
code=$?
printf '%s %s\n' "$nonce" "$code" > "$folder/staging" && /bin/mv -T -- "$folder/staging" "$folder/result" || exit 122
exit 0'''


BASH = ["/usr/bin/setpriv", "--no-new-privs", "--", "/bin/bash", "--noprofile", "--norc", "-p", "-c"]


def observe(container: Path, name: str, script: str, purpose: str, argument: str) -> bytes:
    try:
        result = subprocess.run(
            [container, "exec", name, *BASH, script, purpose, argument],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"sbx: uncertain {purpose} for {name}: timed out") from None
    if result.returncode or result.stderr:
        raise SystemExit(f"sbx: uncertain {purpose} for {name}")
    return result.stdout


def remove_receipt(container: Path, name: str, nonce: str) -> None:
    cleanup = r'''cd -P -- "$1" && [[ $PWD == "$1" && -O . && -f result && ! -L result ]] &&
/bin/rm -- result && /bin/rmdir -- "$1"'''
    observe(container, name, cleanup, "cleanup", f"/tmp/result-{nonce}")


def verify_started(container: Path, name: str, sessions: list[str]) -> None:
    # Only disclose a prefix. A fresh matching directory proves delivery of
    # exec, never completion of the child. Reject ambiguous prefixes.
    marker = r'''paths=(/tmp/result-"$1"*)
dir=${paths[0]}
[[ ${#paths[@]} == 1 && $dir =~ ^/tmp/result-[0-9a-f]{32}$ && -d $dir && ! -L $dir && -O $dir ]] || exit 1
printf '%s' "$dir"'''
    for nonce in sessions:
        if observe(container, name, marker, "start", nonce[:8]) != f"/tmp/result-{nonce}".encode():
            raise SystemExit(f"sbx: unresolved exec on {name}; cannot prove it started")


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


class ClientNotStarted(OSError):
    pass


def run_guest(container: Path, instance: dict, nonce: str, terminal: tuple, ports: list[int]) -> int:
    name = instance["id"]
    command = instance["generation"]["identity"]["command"]
    args = [container, "exec", "-it", name, *BASH, OBSERVER, "observer", nonce, *command]
    try:
        with publish_ports(container, name, ports):
            try:
                child = subprocess.Popen(args)
            except OSError as error:
                raise ClientNotStarted(str(error)) from error
            with child as client:
                try:
                    status = client.wait()
                except (OSError, SystemExit):
                    client.kill()
                    raise
    finally:
        restored = restore_terminal(*terminal)
    check_status(status)
    # One byte more than the longest valid status detects oversized files.
    receipt = r'''[[ -f $1 && ! -L $1 && -O $1 ]] && /usr/bin/head -c 38 -- "$1"'''
    data = observe(container, name, receipt, "receipt", f"/tmp/result-{nonce}/result")
    match = re.fullmatch(nonce.encode() + rb" (0|[1-9][0-9]{0,2})\n", data)
    if not match or int(match[1]) > 255:
        raise SystemExit(f"sbx: uncertain guest status for {name}")
    return int(match[1]) or int(not restored)
