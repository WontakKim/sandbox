from collections.abc import Callable
from contextlib import suppress
import os
from pathlib import Path
import stat
from typing import Never

from ..image.generations import verify_generation
from ..image.trust import current_variant
from ..profiles import Profile, capture_profile
from ..runtime.container import canonical_path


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
        home = Path.home().resolve(strict=True)
        private_root = None
        with suppress(FileNotFoundError):
            private_root = (home / ".sandbox").lstat()
        if private_root and stat.S_ISLNK(private_root.st_mode):
            on_error("~/.sandbox must not be a symbolic link")
        if contains_directory(identity, home) or (
            private_root and contains_directory(private_root, workspace)
        ):
            on_error("choose a directory that does not overlap ~/.sandbox")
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


def verify_created_generation(
    container: Path, state: int, image: str, base: dict, generation: dict, profile: Profile | None,
) -> None:
    if profile is None:
        verify_generation(container, image, base)
    elif current_variant(container, state, image, base, profile) != generation:
        raise SystemExit("sbx: trust generation changed during creation")


def has_matching_profile(name: str, fingerprint: str) -> bool:
    return capture_profile(name).fingerprint == fingerprint
