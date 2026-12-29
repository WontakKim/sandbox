from pathlib import Path
import subprocess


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
