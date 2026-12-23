from collections.abc import Iterator
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import re
import stat
import tomllib


BUILTIN_IMAGES = ("ubuntu", "claude", "codex")
MANAGEMENT_VERBS = ("images", "profiles", "build", "ls", "shell", "stop", "rm")


def is_image_path(value: str) -> bool:
    path = Path(value)
    return path.anchor == "/" and ".." not in path.parts and not path.is_relative_to("/workspace")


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
def open_private_directory(
    path: Path | str, parent: int | None = None, *, check_entries: bool = True,
) -> Iterator[int]:
    if parent is None and not Path(path).is_absolute():
        raise ValueError("HOME must be an absolute directory")
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        original = os.fstat(directory)
        validate_private_permissions(path, original)
        yield directory
        current = os.stat(path, dir_fd=parent, follow_symlinks=False)
        validate_private_permissions(path, current)
        if not os.path.samestat(original, current) or (
            check_entries and get_file_version(current) != get_file_version(original)
        ):
            raise ValueError(f"directory {path!s} changed during capture; retry")
    finally:
        os.close(directory)


def load_defaults() -> dict[str, str]:
    def open_file(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)

    with ExitStack() as stack:
        try:
            # Another first launch can create state/ while we read config.toml.
            root = stack.enter_context(open_private_directory(Path.home() / ".sandbox", check_entries=False))
            info = os.stat("config.toml", dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            return {}
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("config.toml must be a regular file without links")
        validate_private_permissions("config.toml", info)
        version = get_file_version(info)
        with open("config.toml", "rb", opener=open_file) as file:
            if get_file_version(os.fstat(file.fileno())) != version:
                raise ValueError("config.toml changed during capture; retry")
            try:
                defaults = tomllib.load(file)
            except (ValueError, RecursionError):
                raise ValueError("expected valid UTF-8 TOML") from None
        current = os.stat("config.toml", dir_fd=root, follow_symlinks=False)
        if get_file_version(current) != version:
            raise ValueError("config.toml changed during capture; retry")
    for key, name in defaults.items():
        if key not in ("default_image", "default_profile") or not isinstance(name, str):
            raise ValueError("expected default_image and/or default_profile names")
        if key == "default_image" and name in BUILTIN_IMAGES:
            continue
        try:
            validate_user_name(name)
        except ValueError:
            raise ValueError(f"invalid name for {key}") from None
    return defaults
