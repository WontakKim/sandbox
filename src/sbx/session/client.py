from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
import re
import subprocess

from ..runtime.process import check_status, prepare_guest_exec, restore_terminal
from .publish import publish_ports


# Container also returns 1 for transport failures. The observer alone returns
# zero, after publishing the child's eight-bit status on the guest disk.
OBSERVER = r'''nonce=$1; shift
folder=/tmp/result-$nonce
( unset "${!SBX_EXEC_@}" && /bin/mkdir -m 700 -- "$folder" ) || exit 121
trap : INT
"$@"
code=$?
unset "${!SBX_EXEC_@}" || exit 122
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


class ClientNotStarted(OSError):
    pass


def run_guest(
    container: Path, instance: dict, nonce: str, terminal: tuple, ports: list[int], *,
    on_monitoring: Callable[[list[int]], None] | None = None, environment: dict[str, str] | None = None,
    git_user: dict[str, str] | None = None, receipt_lock: AbstractContextManager = nullcontext(),
) -> int:
    name = instance["id"]
    command = instance["generation"]["identity"]["command"]
    try:
        args, client_env = prepare_guest_exec(
            container, name, [*BASH, OBSERVER, "observer", nonce], command, environment=environment, git_user=git_user,
        )
    except (OSError, ValueError) as error:
        raise ClientNotStarted(str(error)) from error
    try:
        with publish_ports(container, name, ports, on_monitoring=on_monitoring):
            try:
                child = subprocess.Popen(args, env=client_env)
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
    with receipt_lock:
        data = observe(container, name, receipt, "receipt", f"/tmp/result-{nonce}/result")
    match = re.fullmatch(nonce.encode() + rb" (0|[1-9][0-9]{0,2})\n", data)
    if not match or int(match[1]) > 255:
        raise SystemExit(f"sbx: uncertain guest status for {name}")
    return int(match[1]) or int(not restored)
