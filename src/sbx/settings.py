from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import re


BUILTIN_IMAGES = ("ubuntu", "claude", "codex")
MANAGEMENT_VERBS = ("images", "profiles", "build", "ls", "shell", "stop", "rm")


def validate_user_name(name: str) -> None:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        raise ValueError(f"invalid name {name!a}: use up to 63 lowercase letters, digits and internal hyphens")
    if name in MANAGEMENT_VERBS or name in BUILTIN_IMAGES or name.startswith("sbx-"):
        raise ValueError(f"reserved name: {name!r}")


def validate_private_permissions(path: Path | str, info: os.stat_result) -> None:
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(f"{path!s} must be owned by you and not writable by group or others")


def get_file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def open_private_directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    if parent is None and not Path(path).is_absolute():
        raise ValueError("HOME must be an absolute directory")
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        original = os.fstat(directory)
        validate_private_permissions(path, original)
        yield directory
        current = os.stat(path, dir_fd=parent, follow_symlinks=False)
        if get_file_version(current) != get_file_version(original):
            raise ValueError(f"directory {path!s} changed during capture; retry")
    finally:
        os.close(directory)
