from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from ..state import check_private_file, get_entry_info, get_private_root
from .container import Instance, canonical_path, require_unique_keys, validate_share_runtime


DISK_FILE = "disk.ext4"
DISK_ID = re.compile(r"sbx-p-[0-9a-f]{32}")
SEED_ID = re.compile(r"sbx-s-[0-9a-f]{32}")


@contextmanager
def _directory(path: Path | str, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (info.st_uid != os.geteuid() or info.st_mode & 0o022
                or parent is not None and info.st_mode != stat.S_IFDIR | 0o700):
            raise PermissionError("unsafe sandbox disk directory")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _locked_root(state: int) -> Iterator[int]:
    with _directory(get_private_root()) as root, _directory("state", root) as current:
        if not os.path.samestat(os.fstat(state), os.fstat(current)):
            raise SystemExit("sbx: sandbox state directory changed")
        yield root


def _disk_path(sandbox: str) -> Path:
    if SEED_ID.fullmatch(sandbox):
        return Path("cache/staging") / sandbox
    return Path("runtime") / sandbox


@contextmanager
def _disk_directory(sandbox: str) -> Iterator[int]:
    with ExitStack() as stack:
        directory = stack.enter_context(_directory(get_private_root()))
        for part in _disk_path(sandbox).parts:
            directory = stack.enter_context(_directory(part, directory))
        yield directory


def _has_disk(runtime: int, sandbox: str) -> bool:
    try:
        with _directory(sandbox, runtime) as directory:
            return get_entry_info(DISK_FILE, dir_fd=directory) is not None
    except FileNotFoundError:
        return False


def _runtime_disk_ids(root: int) -> set[str]:
    if get_entry_info("runtime", dir_fd=root) is None:
        return set()
    with _directory("runtime", root) as runtime:
        return {name for name in os.listdir(runtime) if DISK_ID.fullmatch(name) and _has_disk(runtime, name)}


def runtime_disk_ids(state: int) -> set[str]:
    with _locked_root(state) as root:
        return _runtime_disk_ids(root)


def untracked_runtime_disk_ids() -> set[str]:
    """Report orphan disks when no state exists. This scan cannot establish ownership."""
    try:
        with _directory(get_private_root()) as root:
            return _runtime_disk_ids(root)
    except FileNotFoundError:
        return set()


def disk_exists(state: int, sandbox: str) -> bool:
    if not isinstance(sandbox, str) or not DISK_ID.fullmatch(sandbox):
        raise SystemExit("sbx: invalid sandbox disk ID")
    with _locked_root(state) as root:
        if get_entry_info("runtime", dir_fd=root) is None:
            return False
        with _directory("runtime", root) as runtime:
            return _has_disk(runtime, sandbox)


@dataclass(frozen=True)
class Disk:
    """Callers hold the state and disk locks. A failed operation does not imply that nothing changed."""

    sandbox: str
    device: int
    inode: int

    def __post_init__(self) -> None:
        _validate_sandbox(self.sandbox)

    @property
    def identity(self) -> dict[str, int]:
        return {"device": self.device, "inode": self.inode}

    @property
    def path(self) -> Path:
        home = canonical_path(Path.home().resolve(strict=True))
        return home / ".sbx" / _disk_path(self.sandbox) / DISK_FILE

    def verify_file(self) -> None:
        try:
            with _disk_directory(self.sandbox) as directory:
                info = os.stat(DISK_FILE, dir_fd=directory, follow_symlinks=False)
            if (type(self.device) is not int or type(self.inode) is not int
                    or self.device != info.st_dev or self.inode != info.st_ino
                    or info.st_uid != os.geteuid() or info.st_mode != stat.S_IFREG | 0o600 or info.st_nlink != 1):
                raise ValueError
        except (OSError, ValueError):
            raise SystemExit("sbx: cannot verify the private sandbox disk") from None

    @contextmanager
    def open_file(self) -> Iterator[int]:
        with _disk_directory(self.sandbox) as directory:
            fd = os.open(DISK_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                self._check_entry(directory, fd)
                yield fd
            finally:
                os.close(fd)

    def _check_entry(self, directory: int, fd: int) -> None:
        self.verify_file()
        check_private_file(fd)
        opened = os.fstat(fd)
        entry = os.stat(DISK_FILE, dir_fd=directory, follow_symlinks=False)
        if not os.path.samestat(opened, entry) or (opened.st_dev, opened.st_ino) != (self.device, self.inode):
            raise SystemExit(f"sbx: disk changed for {self.sandbox}")

    def remove_file(self, state: int, fd: int | None) -> None:
        """After verified detachment, use None only to finish an interrupted unlink."""
        if not DISK_ID.fullmatch(self.sandbox):
            raise SystemExit("sbx: expected a runtime disk")
        with _locked_root(state) as root, _directory("runtime", root) as runtime:
            if fd is None and get_entry_info(self.sandbox, dir_fd=runtime) is None:
                os.fsync(runtime)
                return
            with _directory(self.sandbox, runtime) as directory:
                if os.listdir(directory) != ([DISK_FILE] if fd is not None else []):
                    raise SystemExit(f"sbx: unexpected disk directory contents for {self.sandbox}")
                if fd is not None:
                    self._check_entry(directory, fd)
                    os.unlink(DISK_FILE, dir_fd=directory)
                os.fsync(directory)
                current = os.stat(self.sandbox, dir_fd=runtime, follow_symlinks=False)
                if not os.path.samestat(os.fstat(directory), current):
                    raise SystemExit(f"sbx: disk directory changed for {self.sandbox}")
                os.rmdir(self.sandbox, dir_fd=runtime)
            os.fsync(runtime)

    def _request(self, action: str, **fields) -> dict:
        self.verify_file()
        result = _invoke(action, self.sandbox, disk=self.identity, **fields)
        self.verify_file()
        return result


def _launch(instance: Instance) -> dict:
    if any(mount.is_additional for mount in instance.mounts):
        # Native verification requires this exact anchor environment, not the workload's PATH.
        try:
            validate_share_runtime(instance.mounts, instance.generation["identity"]["command"],
                                   ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"])
        except ValueError as error:
            raise SystemExit(f"sbx: {error}") from None
    mounts = [{"source": mount.source, "destination": mount.destination, "kind": mount.kind,
               "writable": mount.is_writable} for mount in instance.mounts]
    return {"workspace": str(instance.workspace), "mounts": mounts, "ssh": instance.forward_agent}


def _owner(instance: Instance) -> dict:
    if (not isinstance(instance.name, str)
            or not re.fullmatch(r"sbx-r-[0-9a-f]{32}", instance.name)
            or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in (instance.token, instance.project))):
        raise SystemExit("sbx: invalid sandbox VM identity")
    run = {"id": instance.name, "token": instance.token, "project": instance.project}
    return {"generation": instance.generation, "run": run}


def _validate_sandbox(sandbox: str) -> None:
    if not isinstance(sandbox, str) or not (DISK_ID.fullmatch(sandbox) or SEED_ID.fullmatch(sandbox)):
        raise SystemExit("sbx: invalid sandbox disk ID")


class ProvisionRejected(SystemExit):
    """No helper is in flight. The caller still has to check whether it left a disk."""


def runtime_executable(*, provisioning: bool = False) -> Path:
    runtime = shutil.which("sbx-runtime")
    if not runtime:
        error = ProvisionRejected if provisioning else SystemExit
        raise error("sbx: install sbx-runtime on PATH to manage Workspace disks")
    return Path(runtime).absolute()


def is_generation(generation: dict) -> bool:
    return (isinstance(generation, dict) and generation.keys() == {"stage", "identity"}
            and isinstance(generation["identity"], dict)
            and generation["identity"].keys() == {"index", "manifest", "layers", "command"})


def _invoke(action: str, sandbox: str, **fields) -> dict:
    if "generation" in fields and not is_generation(fields["generation"]):
        raise SystemExit("sbx: invalid sandbox image generation")
    provisioning = action == "workspace-provision"
    runtime = runtime_executable(provisioning=provisioning)
    try:
        result = subprocess.run(
            [runtime, action], input=json.dumps({"sandbox": sandbox, **fields}).encode(),
            env={"HOME": str(Path.home())}, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=160,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"sbx: sbx-runtime {action} timed out; action not confirmed") from None
    except OSError:
        raise SystemExit("sbx: cannot run sbx-runtime; check the installation") from None
    if result.returncode:
        error = ProvisionRejected if provisioning and result.returncode > 0 else SystemExit
        raise error(f"sbx: cannot confirm sbx-runtime {action}; check Apple Container 1.8.0 and disk access")
    try:
        if len(result.stdout) > 4 << 20:
            raise ValueError
        reply = json.loads(result.stdout.decode(), object_pairs_hook=require_unique_keys)
        if not isinstance(reply, dict):
            raise ValueError
        return reply
    except (ValueError, RecursionError):
        raise SystemExit(f"sbx: invalid sbx-runtime {action} response") from None


def require_cache_detached(name: str, disk: dict) -> None:
    if _invoke("cache-detached", name, disk=disk) != {"state": "absent"}:
        raise SystemExit("sbx: cannot confirm release of the sealed cache disk")


def _provision(sandbox: str, generation: dict, source: dict | None) -> Disk:
    _validate_sandbox(sandbox)
    fields = {"source": source} if source is not None else {}
    result = _invoke("workspace-provision", sandbox, generation=generation, **fields)
    try:
        disk = Disk(sandbox, **result)
    except TypeError:
        raise SystemExit("sbx: invalid sbx-runtime provision response") from None
    disk.verify_file()
    return disk
