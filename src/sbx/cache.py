from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, replace
import errno
import hashlib
import json
import os
from pathlib import Path
from secrets import token_hex
import stat
import struct
import sys
from tempfile import mkdtemp
import time
from uuid import uuid4

from .diagnostics import write_diagnostic
from .host_cas import HostCAs
from .image import selection
from .image.definitions import workspace_image_name
from .image.generations import read_image_record
from .image.trust import variant_key
from .runtime.container import Instance
from .runtime.disk import DISK_FILE, DISK_ID, Disk, ProvisionRejected, SEED_ID, _directory, _locked_root
from .runtime.workspace import Workspace, _valid_generation, provision, require_detached
from .settings import BUILTIN_AGENTS, image_source, validate_user_name
from .state import get_entry_info, read_state, state_lock, write_state
from .workspace.verification import verify_launch_images


def _encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Bundle:
    scope: str
    images: dict[str, dict]
    bases: dict[str, dict]
    trust: str | None
    parent: str | None = None
    workspace: dict | None = None
    format: int = 1
    abi: str = "sbx-guest-containerd-v1"
    platform: str = "linux/arm64"
    snapshotter: str = "overlayfs"

    @property
    def anchor(self) -> dict:
        return self.bases.get("ubuntu", self.images["ubuntu"])

    @property
    def generation(self) -> str:
        return hashlib.sha256(_encode(vars(self))).hexdigest()


def select_bundles(
    container: Path, state: int, name: str, base: dict, selected: dict, host_cas: HostCAs | None,
) -> tuple[Bundle, ...]:
    """Pin the bundle inputs while holding the image-store lock."""
    source = image_source(name)
    if source == "global":
        try:
            validate_user_name(name)
        except ValueError as error:
            raise SystemExit(f"sbx: {error}") from None
    if (read_image_record(state, name) or {}).get("current") != base:
        raise SystemExit("sbx: cannot verify the published image for cache preparation")
    anchor = base if name == "ubuntu" else selection.resolve_generation(container, state, "ubuntu", None)[1]
    ordinary = {"ubuntu": anchor}
    for agent in BUILTIN_AGENTS:
        record = read_image_record(state, agent)
        if record and "current" in record:
            ordinary[agent] = record["current"]
    fingerprint = host_cas.fingerprint if host_cas and host_cas.certificates else None
    sandbox = "sbx-s-" + uuid4().hex
    images = {}
    bases = {}

    def include(image: str, pin: dict) -> None:
        if not _valid_generation(pin):
            raise SystemExit("sbx: invalid published image generation")
        variant = None
        if fingerprint:
            variant = read_state(state, "images", "trust-" + variant_key(image, pin, fingerprint))
        if variant is not None:
            if not _valid_generation(variant):
                raise SystemExit("sbx: invalid trust generation for cache preparation")
            bases[image] = pin
        if image == name and (selected != (variant or pin) or bool(fingerprint) != bool(variant)):
            raise SystemExit("sbx: cannot verify the selected trust generation for cache preparation")
        images[image] = variant or pin
        verify_launch_images(sandbox, anchor, image, images[image], base=bases.get(image),
                             trust=fingerprint if variant else None)

    for image, pin in ordinary.items():
        include(image, pin)
    parent = Bundle("builtin", images.copy(), bases.copy(), fingerprint if bases else None)
    if source == "builtin":
        return (parent,)
    include(name, base)
    return parent, Bundle(f"{source}/{name}", images, bases, fingerprint, parent.generation)


def _seed(container: Path, disk: Disk, anchor: dict, additions: list[dict]) -> None:
    if not SEED_ID.fullmatch(disk.sandbox):
        raise SystemExit("sbx: expected a private preparation disk")
    # The anchor requires /workspace and /workspace/.sbx, and rejects sources inside ~/.sbx.
    workspace = Path(mkdtemp(prefix="sbx-seed-", dir="/tmp")).resolve(strict=True)
    settings = workspace / ".sbx"
    settings.mkdir(mode=0o700)
    root_info, settings_info = workspace.lstat(), settings.lstat()
    instance = Instance("sbx-r-" + uuid4().hex, token_hex(32), workspace, anchor, token_hex(32))
    vm = Workspace(container, disk, instance)
    try:
        vm.create()
        vm.transition("start")
        vm.install()
        if vm.bootstrap_seed(uuid4().hex) != {"state": "ready"}:
            raise SystemExit("sbx: could not bootstrap the preparation VM")
        for generation in additions:
            if vm.prepare_image(uuid4().hex, generation)["state"] != "prepared":
                raise SystemExit("sbx: could not prepare the pinned image")
        if vm.inventory(uuid4().hex) != {"state": "ready", "slots": [], "containers": []}:
            raise SystemExit("sbx: cannot verify an empty preparation VM")
        if vm.shutdown(uuid4().hex) != {"state": "stopped"}:
            raise SystemExit("sbx: cannot confirm a clean shutdown of the preparation VM")
    finally:
        status = vm.inspect()
        if status == "running":
            vm.transition("stop")
        if status is not None:
            vm.transition("delete")
        with _directory(workspace) as root:
            if (not os.path.samestat(root_info, os.fstat(root))
                    or not os.path.samestat(settings_info, os.lstat(".sbx", dir_fd=root))):
                raise SystemExit("sbx: preparation workspace changed")
            os.rmdir(".sbx", dir_fd=root)
        if not os.path.samestat(root_info, workspace.lstat()):
            raise SystemExit("sbx: preparation workspace changed")
        workspace.rmdir()
    if status != "running":
        raise SystemExit("sbx: unexpected loss of the preparation VM")


@contextmanager
def cache_directory(state: int, *parts: str, create: bool = False) -> Iterator[int]:
    with ExitStack() as stack:
        directory = stack.enter_context(_locked_root(state))
        for name in ("cache", *parts):
            if not name or name in (".", "..") or "/" in name:
                raise SystemExit("sbx: invalid cache directory")
            if create and get_entry_info(name, dir_fd=directory) is None:
                os.mkdir(name, 0o700, dir_fd=directory)
                os.fsync(directory)
            directory = stack.enter_context(_directory(name, directory))
        yield directory


@contextmanager
def _immutable_file(directory: int, name: str) -> Iterator[int]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode != stat.S_IFREG | 0o400 or info.st_nlink != 1:
            raise SystemExit("sbx: unsafe prepared cache file")
        yield fd
    finally:
        os.close(fd)


def _disk_digest(fd: int, size: int) -> str:
    # ext4 superblock: clean unmount, journal present, no pending journal replay.
    header = os.pread(fd, 1024, 1024)
    if len(header) != 1024:
        raise SystemExit("sbx: missing ext4 superblock")
    magic, state = struct.unpack_from("<HH", header, 56)
    compatible, incompatible = struct.unpack_from("<II", header, 92)
    blocks, = struct.unpack_from("<I", header, 4)
    shift, = struct.unpack_from("<I", header, 24)
    if (magic != 0xef53 or state != 1 or not compatible & 4 or incompatible & 4
            or shift > 2 or blocks * (1024 << shift) != size):
        raise SystemExit("sbx: expected a clean, complete ext4 disk")

    # Commit to logical size, data ranges and bytes without reading hundreds of GiB of sparse holes.
    digest = hashlib.sha256(struct.pack("<Q", size))
    offset = 0
    while offset < size:
        try:
            start = os.lseek(fd, offset, os.SEEK_DATA)
        except OSError as error:
            if error.errno == errno.ENXIO:
                break
            raise
        end = os.lseek(fd, start, os.SEEK_HOLE)
        if not offset <= start < end <= size:
            raise SystemExit("sbx: cannot verify sparse disk ranges")
        digest.update(struct.pack("<QQ", start, end))
        offset = start
        while offset < end:
            data = os.pread(fd, min(end - offset, 1 << 20), offset)
            if not data:
                raise SystemExit("sbx: incomplete prepared disk")
            digest.update(data)
            offset += len(data)
    return digest.hexdigest()


def _manifest(bundle: Bundle, fd: int) -> dict:
    info = os.fstat(fd)
    digest = _disk_digest(fd, info.st_size)
    if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
        raise SystemExit("sbx: prepared disk changed during verification")
    return {"bundle": vars(bundle), "disk": {"device": info.st_dev, "inode": info.st_ino},
            "size": info.st_size, "sparse_sha256": digest}


def _verify(directory: int, bundle: Bundle) -> dict:
    if set(os.listdir(directory)) != {DISK_FILE, "manifest.json"}:
        raise SystemExit("sbx: incomplete prepared disk bundle")
    with _immutable_file(directory, DISK_FILE) as disk, _immutable_file(directory, "manifest.json") as manifest:
        expected = _manifest(bundle, disk)
        encoded = _encode(expected)
        if os.read(manifest, len(encoded) + 1) != encoded:
            raise SystemExit("sbx: cannot verify the prepared disk manifest")
        return expected


def last_use(state: int, generation: str, disk: dict) -> int | None:
    record = read_state(state, "images", "cache-use-" + generation)
    if record is None:
        return None
    if (record.keys() != {"disk", "used_ns"} or _encode(record["disk"]) != _encode(disk)
            or type(record["used_ns"]) is not int or record["used_ns"] <= 0):
        raise ValueError("invalid cache usage record")
    return record["used_ns"]


def _record_use(state: int, bundle: Bundle, disk: dict) -> None:
    try:
        last_use(state, bundle.generation, disk)
        write_state(state, "images", "cache-use-" + bundle.generation, {"disk": disk, "used_ns": time.time_ns()})
    except (OSError, ValueError, RecursionError, SystemExit):
        write_diagnostic("sbx: warning: could not record the last use of the prepared cache", is_warning=True)


def _clone(state: int, bundle: Bundle, sandbox: str) -> Disk:
    is_runtime = DISK_ID.fullmatch(sandbox) is not None
    with ExitStack() as locks:
        try:
            # Derived seeds already hold the prepared lock throughout publication.
            if is_runtime:
                locks.enter_context(state_lock("prepared"))
            source_directory = cache_directory(state, "prepared", *bundle.scope.split("/"), bundle.generation)
            expected = _verify(locks.enter_context(source_directory), bundle)
        except (OSError, SystemExit) as error:
            if not is_runtime:
                raise
            detail = error.code if isinstance(error, SystemExit) else f"sbx: cannot verify prepared disk: {error}"
            raise ProvisionRejected(detail) from None
        source = {"bundle": f"{bundle.scope}/{bundle.generation}", "disk": expected["disk"]}
        clone = provision(sandbox, bundle.anchor, source=source)
        with clone.open_file() as fd:
            if clone.identity == source["disk"] or _manifest(bundle, fd) != expected | {"disk": clone.identity}:
                raise SystemExit("sbx: cannot verify the prepared disk clone")
            clone.verify_file()
        _record_use(state, bundle, expected["disk"])
        return clone


def clone_bundle(state: int, bundle: Bundle, sandbox: str) -> Disk:
    """Clone a verified selection into the caller's reserved runtime disk ID, never a seed."""
    if not DISK_ID.fullmatch(sandbox):
        raise SystemExit("sbx: expected a reserved runtime disk ID")
    return _clone(state, bundle, sandbox)


def _publish(state: int, disk: Disk, directory: int, scope: int, bundle: Bundle) -> None:
    with cache_directory(state, "staging") as staging, cache_directory(state, "prepared", *bundle.scope.split("/")) as current:
        if (not os.path.samestat(os.fstat(current), os.fstat(scope))
                or not os.path.samestat(os.lstat(disk.sandbox, dir_fd=staging), os.fstat(directory))
                or _verify(directory, bundle)["disk"] != disk.identity):
            raise SystemExit("sbx: prepared cache changed during publication")
        os.fsync(directory)
        # os.rename can replace an unrelated empty directory even after an absence check.
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform == "darwin":
            rename, exclusive = libc.renameatx_np, 4  # RENAME_EXCL
        else:
            rename, exclusive = libc.renameat2, 1  # Linux RENAME_NOREPLACE
        if rename(staging, disk.sandbox.encode(), scope, bundle.generation.encode(), exclusive):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
        os.fsync(scope)
        os.fsync(staging)


def _write_record(directory: int, name: str, record: dict) -> os.stat_result:
    fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o400, dir_fd=directory)
    with os.fdopen(fd, "wb") as file:
        file.write(_encode(record))
        file.flush()
        os.fsync(fd)
        os.fsync(directory)
        return os.fstat(fd)


def _populate(container: Path, disk: Disk, fd: int, staging: int, directory: int,
              bundle: Bundle, parent: Bundle | None) -> None:
    included = [pin["identity"] for pin in parent.images.values()] if parent else []
    additions = []
    for pin in bundle.images.values():
        if pin["identity"] not in included:
            additions.append(pin)
            included.append(pin["identity"])
    marker = _write_record(directory, "seed.json", {"sandbox": disk.sandbox, "disk": disk.identity})

    def remove_marker() -> None:
        if not os.path.samestat(marker, os.lstat("seed.json", dir_fd=directory)):
            raise SystemExit("sbx: preparation ownership record changed")
        os.unlink("seed.json", dir_fd=directory)

    try:
        _seed(container, disk, bundle.anchor, additions)
    except (OSError, SystemExit, KeyboardInterrupt):
        require_detached(disk)
        disk._check_entry(directory, fd)
        if set(os.listdir(directory)) == {DISK_FILE, "seed.json"}:
            remove_marker()
            os.unlink(DISK_FILE, dir_fd=directory)
            os.fsync(directory)
            if os.path.samestat(os.fstat(directory), os.lstat(disk.sandbox, dir_fd=staging)):
                os.rmdir(disk.sandbox, dir_fd=staging)
                os.fsync(staging)
        raise
    require_detached(disk)
    disk._check_entry(directory, fd)
    os.fsync(fd)
    record = _manifest(bundle, fd)
    _write_record(directory, "manifest.json", record)
    os.fchmod(fd, 0o400)
    os.fsync(fd)
    remove_marker()


def _prepare(container: Path, state: int, bundle: Bundle, parent: Bundle | None) -> None:
    with cache_directory(state, "prepared", *bundle.scope.split("/"), create=True) as scope:
        if get_entry_info(bundle.generation, dir_fd=scope) is not None:
            with _directory(bundle.generation, scope) as directory:
                _record_use(state, bundle, _verify(directory, bundle)["disk"])
            return
        sandbox = "sbx-s-" + uuid4().hex
        with cache_directory(state, "staging", create=True) as staging:
            os.mkdir(sandbox, 0o700, dir_fd=staging)
            with _directory(sandbox, staging) as directory:
                disk = _clone(state, parent, sandbox) if parent else provision(sandbox, bundle.anchor)
                with state_lock(f"disk-{disk.device}-{disk.inode}", wait=False) as locked, disk.open_file() as fd:
                    if not os.path.samestat(os.fstat(state), os.fstat(locked)):
                        raise SystemExit("sbx: sandbox state directory changed")
                    disk._check_entry(directory, fd)
                    _populate(container, disk, fd, staging, directory, bundle, parent)
                    _publish(state, disk, directory, scope, bundle)
                    _record_use(state, bundle, disk.identity)


def prepare_bundle(
    container: Path, state: int, name: str, base: dict, selected: dict, host_cas: HostCAs | None,
    *, workspace: Path | None = None,
) -> Bundle:
    """Prepare from an already verified selection under the caller's images lock."""
    bundles = select_bundles(container, state, name, base, selected, host_cas)
    if image_source(name) == "workspace":
        if workspace is None or not workspace.is_absolute():
            raise SystemExit("sbx: missing workspace for cache preparation")
        info = workspace.lstat()
        if not stat.S_ISDIR(info.st_mode) or workspace_image_name(workspace, info.st_dev, info.st_ino) != name:
            raise SystemExit("sbx: workspace changed during cache preparation")
        source = {"path": str(workspace), "device": info.st_dev, "inode": info.st_ino}
        bundles = bundles[0], replace(bundles[-1], workspace=source)
    with state_lock("prepared"):
        parent = None
        for bundle in bundles:
            _prepare(container, state, bundle, parent)
            parent = bundle
    return bundles[-1]
