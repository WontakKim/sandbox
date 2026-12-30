from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
import errno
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
    return home / ".sbx"


def check_private_file(fd: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("expected a regular file with exactly one link")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError("state file must be owned by you with mode 0600")


@contextmanager
def _directory(path: Path | str, parent: int | None, *, create: bool) -> Iterator[int]:
    if create:
        with suppress(FileExistsError):
            os.mkdir(path, 0o700, dir_fd=parent)
            if parent is not None:
                os.fsync(parent)
    directory = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise PermissionError(f"{path} must be owned by you and not writable by others")
        if parent is not None and stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError(f"{path} directory must have mode 0700")
        yield directory
    finally:
        os.close(directory)


@contextmanager
def open_state_root(*, create: bool = False) -> Iterator[int]:
    with _directory(get_private_root(), None, create=create) as root, _directory("state", root, create=create) as state:
        yield state


@contextmanager
def state_directory(state: int, family: str, *, create: bool = False) -> Iterator[int]:
    if family not in ("images", "workspaces", "operations", "locks"):
        raise ValueError("invalid state directory")
    with _directory(family, state, create=create) as directory:
        yield directory


@contextmanager
def operation_export(filename: str) -> Iterator[tuple[Path, int]]:
    if "/" in filename:
        raise ValueError("export name cannot contain a path separator")
    with open_state_root() as state, state_directory(state, "operations", create=True) as operations:
        name = uuid4().hex
        os.mkdir(name, 0o700, dir_fd=operations)
        with _directory(name, operations, create=False) as folder:
            directory = get_private_root() / "state/operations" / name
            try:
                if not os.path.samestat(os.fstat(folder), os.lstat(directory)):
                    raise OSError("export directory changed")
                yield directory / filename, folder
            finally:
                with suppress(FileNotFoundError):
                    os.unlink(filename, dir_fd=folder)
                if not os.path.samestat(os.fstat(folder), os.lstat(name, dir_fd=operations)):
                    raise OSError("export directory changed")
                os.rmdir(name, dir_fd=operations)


class StateLockBusy(SystemExit):
    """A nonblocking lock attempt conflicted with an existing holder."""


@contextmanager
def state_lock(name: str, *, wait: bool = True, create: bool = True) -> Iterator[int]:
    """Yield the pinned state root, not the lock directory, for the lifetime of the lock."""
    if "/" in name:
        raise ValueError("lock name cannot contain a path separator")
    message = f"sbx: cannot lock ~/.sbx/state/locks/{name}.lock"
    with ExitStack() as handles:
        try:
            state = handles.enter_context(open_state_root(create=create))
            directory = handles.enter_context(state_directory(state, "locks", create=create))
            filename = f"{name}.lock"
            # Concurrent O_CREAT can return ENOENT on macOS. Elect one creator and reuse its inode.
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                lock = os.open(filename, flags | (os.O_CREAT | os.O_EXCL if create else 0), 0o600, dir_fd=directory)
                is_new = create
            except FileExistsError:
                lock = os.open(filename, flags, dir_fd=directory)
                is_new = False
            handles.callback(os.close, lock)
            check_private_file(lock)
            if is_new:
                os.fsync(directory)
            try:
                fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                if wait or error.errno != errno.EWOULDBLOCK:
                    raise
                raise StateLockBusy(f"{message}: {error}") from None
            if (not os.path.samestat(os.fstat(directory), os.lstat("locks", dir_fd=state))
                    or not os.path.samestat(os.fstat(lock), os.lstat(filename, dir_fd=directory))):
                raise OSError("state lock changed while waiting")
        except OSError as error:
            raise SystemExit(f"{message}: {error}") from None
        yield state


def list_state(state: int, family: str) -> list[str]:
    try:
        with state_directory(state, family) as directory:
            return os.listdir(directory)
    except FileNotFoundError:
        return []


def _record_filename(name: str) -> str:
    if "/" in name:
        raise ValueError("state name cannot contain a path separator")
    return f"{name}.json"


def has_state(family: str, name: str) -> bool:
    filename = _record_filename(name)
    try:
        with open_state_root() as state, state_directory(state, family) as directory:
            info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"expected a regular state file for {name}")
    return True


def remove_state(state: int, family: str, name: str) -> None:
    filename = _record_filename(name)
    with state_directory(state, family) as directory:
        os.unlink(filename, dir_fd=directory)
        os.fsync(directory)


def read_state(state: int, family: str, name: str) -> dict | None:
    filename = _record_filename(name)

    def open_record(path: str, flags: int) -> int:
        with state_directory(state, family) as directory:
            return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

    try:
        file = open(filename, "rb", opener=open_record)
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


def write_state(state: int, family: str, name: str, record: dict) -> None:
    filename = _record_filename(name)
    with state_directory(state, family, create=True) as directory:
        temporary = f".{uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w") as file:
                check_private_file(fd)
                json.dump(record, file)
                file.flush()
                os.fsync(fd)
            os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
