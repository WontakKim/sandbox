from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import os
from pathlib import Path
import stat


@contextmanager
def state_lock(name: str) -> Iterator[None]:
    if "/" in name:
        raise ValueError("lock name cannot contain a path separator")
    with ExitStack() as handles:
        try:
            directory = None
            for path in (Path.home() / ".sandbox", "state"):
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
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("expected a regular file with exactly one link")
            if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise PermissionError("lock file must be owned by you with mode 0600")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as error:
            raise SystemExit(f"sbx: cannot lock ~/.sandbox/state/{name}.lock: {error}") from None
        yield
