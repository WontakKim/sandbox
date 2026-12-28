from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import stat
from uuid import uuid4


def get_entry_info(path: Path | str, *, dir_fd: int | None = None) -> os.stat_result | None:
    try:
        return os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def get_private_root() -> Path:
    home = Path.home()
    if os.environ.get("HOME") == "" or not home.is_absolute() or ".." in home.parts:
        raise SystemExit("sbx: set HOME to an absolute directory without '..'")
    root = home / ".sbx"
    try:
        legacy = get_entry_info(home / ".sandbox")
        if legacy is None:
            return root
        backup_advice = ("This CLI can't reopen disks created without read-only protection for /workspace/.sbx. "
                         "Use the previous CLI to back up any guest files you need. "
                         "Then close all sessions before switching versions.")
        if get_entry_info(root) is not None:
            raise SystemExit("sbx: both ~/.sandbox and ~/.sbx exist. Review both manually. "
                             f"Do not merge or overwrite them. {backup_advice}")
    except OSError as error:
        raise SystemExit(f"sbx: cannot check ~/.sandbox and ~/.sbx: {error}") from None
    if not stat.S_ISDIR(legacy.st_mode):
        raise SystemExit("sbx: ~/.sandbox is a link or not a directory; inspect it manually before using ~/.sbx")
    raise SystemExit(f"sbx: ~/.sandbox exists. {backup_advice} "
                     "To migrate, manually rename the entire ~/.sandbox directory to ~/.sbx; "
                     "do not overwrite an existing directory.")


def check_private_file(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("expected a regular file with exactly one link")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError("state file must be owned by you with mode 0600")


@contextmanager
def state_lock(name: str, *, wait: bool = True) -> Iterator[int]:
    if "/" in name:
        raise ValueError("lock name cannot contain a path separator")
    with ExitStack() as handles:
        try:
            directory = None
            for path in (get_private_root(), "state"):
                with suppress(FileExistsError):
                    os.mkdir(path, 0o700, dir_fd=directory)
                directory = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                handles.callback(os.close, directory)
                info = os.fstat(directory)
                if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise PermissionError(f"{path} must be owned by you and not writable by others")
                if path == "state" and stat.S_IMODE(info.st_mode) != 0o700:
                    raise PermissionError("state directory must have mode 0700")

            filename = f"{name}.lock"
            # Concurrent O_CREAT can return ENOENT on macOS. Elect one creator and reuse its inode.
            try:
                lock = os.open(filename, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            except FileExistsError:
                lock = os.open(filename, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            handles.callback(os.close, lock)
            check_private_file(lock)
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise SystemExit(f"sbx: cannot lock ~/.sbx/state/{name}.lock: {error}") from None
        yield directory


def read_state(directory: int, name: str) -> dict | None:
    if "/" in name:
        raise ValueError("state name cannot contain a path separator")

    def open_record(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

    try:
        file = open(f"{name}.json", "rb", opener=open_record)
    except FileNotFoundError:
        return None
    with file:
        check_private_file(file.fileno())
        try:
            record = json.load(file)
            if not isinstance(record, dict):
                raise ValueError
            return record
        except ValueError:
            raise SystemExit(f"sbx: invalid state for {name}") from None


def write_state(directory: int, name: str, record: dict) -> None:
    if "/" in name:
        raise ValueError("state name cannot contain a path separator")
    temporary = f".{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w") as file:
            check_private_file(fd)
            json.dump(record, file)
            file.flush()
            os.fsync(fd)
        os.replace(temporary, f"{name}.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
