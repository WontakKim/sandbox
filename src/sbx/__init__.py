import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import termios
from uuid import uuid4


def prepare_runtime(container: Path) -> None:
    status = subprocess.run(
        [container, "system", "status", "--format", "json"], stdout=subprocess.PIPE
    )
    try:
        info = json.loads(status.stdout)
    except ValueError:
        raise SystemExit("sbx: cannot read `container system status --format json`") from None

    match status.returncode, info:
        case 1, {"status": "unregistered" | "not running"}:
            command = ["start", "--enable-kernel-install"]
        case 0, {"status": "running", "paths": {"appRoot": str(root)}} if root.startswith("/"):
            # Container 1.8 has no kernel query; KernelService checks this default symlink.
            if (Path(root) / "kernels/default.kernel-arm64").exists():
                return
            command = ["kernel", "set", "--recommended"]
        case _:
            raise SystemExit("sbx: unexpected `container system status`; check Apple Container version")

    result = subprocess.run([container, "system", *command])
    if result.returncode:
        raise SystemExit(result.returncode)


def on_termination(signum: int, frame) -> None:
    raise SystemExit(128 + signum)


def run_shell(container: Path, workspace: Path) -> int:
    name = f"sbx-{uuid4().hex}"
    # Resolve `.` in the child so path characters never enter --mount's grammar.
    command = [
        container, "run", "--interactive", "--tty", "--rm", "--name", name,
        "--platform", "linux/arm64",
        "--mount", "type=bind,source=.,target=/workspace",
        "--workdir", "/workspace",
        "ubuntu:24.04", "/bin/bash",
    ]
    try:
        terminal = termios.tcgetattr(0) if os.isatty(0) else None
    except termios.error as error:
        raise SystemExit(f"sbx: cannot read terminal settings: {error}") from None

    try:
        code = subprocess.run(command, cwd=workspace).returncode
        if code < 0:
            raise SystemExit(128 - code)
        return code
    except SystemExit:
        # --rm removes a stopped VM, but losing the TTY client may leave it running.
        try:
            if terminal and os.isatty(0):
                termios.tcsetattr(0, termios.TCSAFLUSH, terminal)
        except termios.error as error:
            # Buffered stderr can fail at shutdown and replace the signal exit with 120.
            with suppress(OSError):
                os.write(2, f"sbx: cannot restore terminal: {error}\n".encode())
        finally:
            subprocess.run([container, "delete", "--force", name], stdout=subprocess.DEVNULL)
        raise


def contains_directory(root: os.stat_result, directory: Path) -> bool:
    return any(os.path.samestat(root, path.stat()) for path in (directory, *directory.parents))


def resolve_workspace(directory: str, parser: argparse.ArgumentParser) -> tuple[Path, os.stat_result]:
    try:
        workspace = Path(directory).expanduser().resolve(strict=True)
        identity = workspace.stat()
        if not directory or not stat.S_ISDIR(identity.st_mode):
            parser.error(f"not a directory: {directory!r}")

        home = Path.home().resolve(strict=True)
        private_root = None
        with suppress(FileNotFoundError):
            private_root = (home / ".sandbox").lstat()
        if private_root and stat.S_ISLNK(private_root.st_mode):
            parser.error("~/.sandbox must not be a symbolic link")
        if contains_directory(identity, home) or (
            private_root and contains_directory(private_root, workspace)
        ):
            parser.error("choose a directory that does not overlap ~/.sandbox")
    except (OSError, RuntimeError) as error:
        parser.error(f"cannot resolve directory: {error}")
    return workspace, identity


def main() -> int:
    parser = argparse.ArgumentParser(prog="sbx")
    parser.add_argument("directory")
    directory = parser.parse_args().directory
    _, identity = resolve_workspace(directory, parser)

    executable = shutil.which("container")
    if not executable:
        raise SystemExit("sbx: install Apple Container: https://github.com/apple/container/releases")
    container = Path(executable).absolute()
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, on_termination)
    try:
        prepare_runtime(container)
        workspace, current_identity = resolve_workspace(directory, parser)
        if not os.path.samestat(identity, current_identity):
            parser.error("workspace directory changed during setup")
        return run_shell(container, workspace)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
