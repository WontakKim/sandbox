from collections.abc import Callable
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import stat
from typing import Never

from ..host_cas import HostCAs
from ..image.generations import verify_generation
from ..image.trust import current_variant
from ..runtime.container import WORKSPACE_SETTINGS, canonical_path
from ..state import get_entry_info, get_private_root
from .client import observe


def contains_directory(root: os.stat_result, directory: Path) -> bool:
    return any(os.path.samestat(root, path.stat()) for path in (directory, *directory.parents))


def resolve_workspace(directory: str, on_error: Callable[[str], Never]) -> tuple[Path, os.stat_result]:
    try:
        workspace = Path(directory).expanduser().resolve(strict=True)
        identity = workspace.stat()
        if not directory or not stat.S_ISDIR(identity.st_mode):
            on_error(f"not a directory: {directory!r}")
        if not os.access(workspace, os.X_OK):
            on_error(f"cannot enter directory: {directory!r}")

        workspace = canonical_path(workspace)
        private = get_private_root()
        home = private.parent.resolve(strict=True)
        private_root = get_entry_info(private)
        if private_root and stat.S_ISLNK(private_root.st_mode):
            on_error("~/.sbx must not be a symbolic link")
        if contains_directory(identity, home) or (
            private_root and contains_directory(private_root, workspace)
        ):
            on_error("choose a directory that does not overlap ~/.sbx")
    except (OSError, RuntimeError) as error:
        on_error(f"cannot resolve directory: {error}")
    return workspace, identity


def recheck_workspace(
    directory: str, workspace: Path, identity: os.stat_result, on_error: Callable[[str], Never],
) -> Path:
    current, current_identity = resolve_workspace(directory, on_error)
    if current != workspace or not os.path.samestat(identity, current_identity):
        on_error("workspace directory changed during setup")
    return workspace


def ensure_workspace_settings_directory(
    workspace: Path, identity: os.stat_result, expected: os.stat_result | None = None,
) -> os.stat_result:
    try:
        with ExitStack() as stack:
            root = os.open(workspace, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, root)
            if not os.path.samestat(os.fstat(root), identity):
                raise SystemExit("sbx: workspace directory changed during setup")
            current = get_entry_info(".sbx", dir_fd=root)
            if expected is not None and (current is None or not os.path.samestat(current, expected)):
                raise SystemExit("sbx: workspace .sbx directory changed during setup; review it and retry")
            if current is None:
                # Container 1.8 silently skips --read-only-path if the directory is absent at startup.
                with suppress(FileExistsError):
                    os.mkdir(".sbx", dir_fd=root)
                current = os.stat(".sbx", dir_fd=root, follow_symlinks=False)
            if not stat.S_ISDIR(current.st_mode):
                raise SystemExit("sbx: workspace .sbx must be a directory, not a file or symbolic link")
            return current
    except OSError as error:
        raise SystemExit(f"sbx: cannot prepare workspace .sbx directory: {error.strerror}") from None


def verify_workspace_mount(container: Path, name: str) -> None:
    data = observe(container, name, 'exec /usr/bin/cat -- "$1"', ".sbx mount", "/proc/self/mountinfo")
    # Field 6 describes this mount; the shared virtiofs superblock can still be writable.
    mounts = []
    for line in data.splitlines():
        fields = line.split()
        if len(fields) >= 10 and fields[4] == WORKSPACE_SETTINGS.encode():
            mounts.append(fields[5].split(b","))
    if len(mounts) != 1 or b"ro" not in mounts[0] or b"rw" in mounts[0]:
        raise SystemExit(f"sbx: cannot verify a read-only {WORKSPACE_SETTINGS} mount on {name}; "
                         "check the workspace directory and Apple Container version")


def verify_created_generation(
    container: Path, state: int, image: str, base: dict, generation: dict, host_cas: HostCAs | None,
) -> None:
    if host_cas is None or not host_cas.certificates:
        verify_generation(container, image, base)
    elif current_variant(container, state, image, base, host_cas) != generation:
        raise SystemExit("sbx: trust generation changed during creation")
