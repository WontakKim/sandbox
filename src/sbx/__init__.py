import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import termios
from uuid import uuid4

from .build import build_image, current_image, load_builtin
from .definitions import list_images, load_definition
from .profiles import capture_profile, list_profiles
from .settings import BUILTIN_IMAGES
from .state import state_lock
from .trust import build_variant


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
        is_blocking = os.get_blocking(0)
    except (termios.error, OSError) as error:
        raise SystemExit(f"sbx: cannot read terminal settings: {error}") from None

    try:
        try:
            code = subprocess.run(command, cwd=workspace).returncode
        finally:
            is_restored = restore_terminal(terminal, is_blocking)
        if code < 0:
            raise SystemExit(128 - code)
        if code == 0 and not is_restored:
            return 1
        return code
    except SystemExit:
        # --rm removes a stopped VM, but losing the TTY client may leave it running.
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
    if len(sys.argv) > 1 and sys.argv[1] in ("images", "profiles"):
        parser = argparse.ArgumentParser(prog=f"sbx {sys.argv[1]}")
        parser.parse_args(sys.argv[2:])
        if sys.argv[1] == "images":
            return list_images()
        try:
            names = list_profiles()
        except (OSError, ValueError) as error:
            parser.error(f"cannot list profiles: {error}")
        for name in names:
            print(name)
        return 0

    if sys.argv[1:2] == ["build"]:
        parser = argparse.ArgumentParser(prog="sbx build", allow_abbrev=False)
        parser.add_argument("image", help="packaged or trusted local image name")
        selection = parser.add_mutually_exclusive_group()
        selection.add_argument("-p", "--profile", help="build a separate image with this CA profile")
        selection.add_argument("--no-profile", action="store_true", help="build the ordinary image")
        options = parser.parse_args(sys.argv[2:])
        image = options.image
        try:
            profile = capture_profile(options.profile) if options.profile is not None else None
        except (OSError, ValueError) as error:
            parser.error(f"cannot load profile {options.profile!r}: {error}")
        try:
            definition = load_builtin(image) if image in BUILTIN_IMAGES else load_definition(image)
        except (OSError, ValueError) as error:
            parser.error(f"cannot load user image {image!r}: {error}")
    else:
        image = None
        parser = argparse.ArgumentParser(
            prog="sbx", allow_abbrev=False,
            epilog="Use sbx images to list definitions and build records, sbx profiles to list "
                   "local CA profiles, or sbx build IMAGE to build a packaged or trusted user image."
        )
        parser.add_argument("--ephemeral", action="store_true", help="open Bash in a disposable VM")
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
        with state_lock("startup"):
            prepare_runtime(container)
        if image:
            with state_lock("images") as state:
                if profile is None:
                    build_image(container, state, image, definition)
                else:
                    base = current_image(container, state, image)
                    if base is None:
                        base = build_image(container, state, image, definition)
                    build_variant(container, state, image, base, profile)
            return 0
        workspace, current_identity = resolve_workspace(directory, parser)
        if not os.path.samestat(identity, current_identity):
            parser.error("workspace directory changed during setup")
        return run_shell(container, workspace)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
