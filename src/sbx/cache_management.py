from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
import ctypes
from dataclasses import dataclass, fields, replace
import fcntl
import json
import os
from pathlib import Path
import re
import struct
import sys
import time

from .cache import Bundle, _encode, _immutable_file, _manifest, _verify, cache_directory, last_use
from .image.definitions import workspace_image_name
from .image.generations import read_image_record
from .image.trust import variant_key
from .runtime.disk import DISK_FILE, SEED_ID, Disk, _directory, _locked_root, require_cache_detached
from .runtime.workspace import _check_anchor, _valid_generation, require_detached
from .settings import BUILTIN_IMAGES, get_file_version, is_workspace_image, open_private_directory, validate_user_name
from .state import get_entry_info, get_private_root, read_state, remove_state, state_lock
from .terminal import print_table
from .workspace.inventory import format_bytes, format_uptime, table_widths
from .workspace.persistent import display_workspace


def exclusive_bytes(fd: int) -> int | None:
    if sys.platform != "darwin":
        return None
    # Darwin sys/attr.h: request ATTR_CMN_RETURNED_ATTRS and ATTR_CMNEXT_PRIVATESIZE.
    # The extended common bitmap occupies the fork attribute word.
    attrs = struct.pack("HH5I", 5, 0, 0x80000000, 0, 0, 0, 8)
    response = ctypes.create_string_buffer(32)
    if ctypes.CDLL(None).fgetattrlist(fd, attrs, response, len(response), 0x20):  # FSOPT_ATTR_CMN_EXTENDED
        return None
    length, *returned, private = struct.unpack("6Iq", response.raw)
    if length != 32 or returned != [0x80000000, 0, 0, 0, 8] or not 0 <= private <= os.fstat(fd).st_blocks * 512:
        return None
    return private


def _has_cache() -> bool:
    try:
        with _directory(get_private_root()) as root:
            return get_entry_info("cache", dir_fd=root) is not None
    except FileNotFoundError:
        return False
    except OSError as error:
        raise SystemExit(f"sbx: cannot inspect cache: {error}") from None


@contextmanager
def _locked_cache() -> Iterator[int]:
    with (state_lock("images", wait=False, create=False) as state,
          state_lock("prepared", wait=False, create=False) as locked):
        if not os.path.samestat(os.fstat(state), os.fstat(locked)):
            raise SystemExit("sbx: cache state directory changed")
        try:
            yield state
        except (OSError, ValueError, RecursionError) as error:
            raise SystemExit(f"sbx: cannot verify cache: {error}") from None


def _entries(state: int, *parts: str) -> list[str]:
    try:
        with cache_directory(state, *parts) as directory:
            return sorted(os.listdir(directory))
    except FileNotFoundError:
        return []


def _prepared_paths(state: int) -> Iterator[tuple[str, ...]]:
    for source in _entries(state, "prepared"):
        if source not in ("builtin", "global", "workspace"):
            continue
        scopes = [(source,)] if source == "builtin" else [
            (source, name) for name in _entries(state, "prepared", source)
        ]
        for scope in scopes:
            for generation in _entries(state, "prepared", *scope):
                if re.fullmatch("[0-9a-f]{64}", generation):
                    yield ("prepared", *scope, generation)


def _check_pin(name: str, pin: dict) -> None:
    if not _valid_generation(pin) or not pin["stage"].startswith(f"sbx/{name}:"):
        raise ValueError("invalid image pin")
    if name == "ubuntu":
        _check_anchor(pin)


def _check_variant(name: str, base: dict, trust: str, selected: dict) -> None:
    key = variant_key(name, base, trust)
    if not _valid_generation(selected) or not selected["stage"].startswith(f"sbx/sbx-trust:{key}-"):
        raise ValueError("invalid trust pin")
    ordinary, variant = base["identity"], selected["identity"]
    layers = ordinary["layers"]
    if (variant["command"] != ordinary["command"] or variant["layers"] == layers
            or variant["layers"][:len(layers)] != layers):
        raise ValueError("invalid trust variant")


def _validate_bundle(bundle: Bundle) -> None:
    if (not isinstance(bundle.scope, str) or type(bundle.format) is not int or not 0 <= bundle.format <= Bundle.format
            or not all(isinstance(value, str) and value for value in (bundle.abi, bundle.platform, bundle.snapshotter))
            or not isinstance(bundle.images, dict) or "ubuntu" not in bundle.images
            or not isinstance(bundle.bases, dict) or not bundle.bases.keys() <= bundle.images.keys()):
        raise ValueError("invalid bundle metadata")
    if bundle.bases:
        if not isinstance(bundle.trust, str) or not re.fullmatch("[0-9a-f]{64}", bundle.trust):
            raise ValueError("invalid trust fingerprint")
    elif bundle.trust is not None:
        raise ValueError("unexpected trust fingerprint")
    source, _, name = bundle.scope.partition("/")
    extra = bundle.images.keys() - set(BUILTIN_IMAGES)
    if source == "workspace":
        workspace = bundle.workspace
        if (not is_workspace_image(name) or not isinstance(workspace, dict)
                or workspace.keys() != {"path", "device", "inode"} or not isinstance(workspace["path"], str)
                or type(workspace["device"]) is not int or type(workspace["inode"]) is not int):
            raise ValueError("invalid workspace identity")
        path = Path(workspace["path"])
        if (path.anchor != "/" or ".." in path.parts or str(path) != workspace["path"] or "\0" in str(path)
                or workspace_image_name(path, workspace["device"], workspace["inode"]) != name):
            raise ValueError("invalid workspace path")
    elif bundle.workspace is not None:
        raise ValueError("unexpected workspace")
    elif source == "global":
        validate_user_name(name)
    elif bundle.scope != "builtin" or extra or bundle.parent is not None:
        raise ValueError("invalid builtin bundle")
    if name:
        if extra != {name}:
            raise ValueError("unexpected image set")
        if bundle.trust and name not in bundle.bases:
            raise ValueError("missing trust variant for the selected image")
        bases = {key: pin for key, pin in bundle.bases.items() if key != name}
        images = {key: pin for key, pin in bundle.images.items() if key != name}
        parent = replace(bundle, scope="builtin", images=images, bases=bases, trust=bundle.trust if bases else None,
                         workspace=None, parent=None)
        if bundle.parent != parent.generation:
            raise ValueError("incorrect builtin parent")
    for image, pin in bundle.images.items():
        _check_pin(image, bundle.bases.get(image, pin))
        if image in bundle.bases:
            _check_variant(image, bundle.bases[image], bundle.trust, pin)


def _read_bundle(directory: int) -> Bundle:
    with _immutable_file(directory, "manifest.json") as fd:
        record = json.loads(os.read(fd, (4 << 20) + 1))
    data = record.get("bundle") if isinstance(record, dict) else None
    if not isinstance(data, dict) or data.keys() != {field.name for field in fields(Bundle)}:
        raise ValueError("incomplete bundle metadata")
    bundle = Bundle(**data)
    _validate_bundle(bundle)
    return bundle


def _prepared(directory: int, path: tuple[str, ...]) -> tuple[Bundle, dict]:
    bundle = _read_bundle(directory)
    if path[1:-1] != tuple(bundle.scope.split("/")) or path[-1] != bundle.generation:
        raise ValueError("incorrect bundle location")
    return bundle, _verify(directory, bundle)["disk"]


def list_caches() -> int:
    headers = ("SOURCE", "NAME", "ALLOCATED", "EXCLUSIVE", "LAST USED")
    rows = []
    if not _has_cache():
        print_table(headers, rows, status_colors={})
        return 0
    with _locked_cache() as state:
        for path in _prepared_paths(state):
            with cache_directory(state, *path) as directory:
                bundle, identity = _prepared(directory, path)
                with _immutable_file(directory, DISK_FILE) as disk:
                    info = os.fstat(disk)
                    if identity != {"device": info.st_dev, "inode": info.st_ino}:
                        raise ValueError("disk changed during inspection")
                    exclusive = exclusive_bytes(disk)
            try:
                used = last_use(state, bundle.generation, identity)
            except (OSError, ValueError, RecursionError, SystemExit):
                used = None
            now = time.time_ns()
            age = format_uptime((now - used) // 10**9) + " ago" if used and used <= now else "?"
            source, _, name = bundle.scope.partition("/")
            if bundle.workspace:
                name = display_workspace(bundle.workspace["path"])
            rows.append((source, name or "-", format_bytes(info.st_blocks * 512), format_bytes(exclusive), age))
    _, width = table_widths(headers, rows)
    print_table(headers, rows, right_align=("ALLOCATED", "EXCLUSIVE"), status_colors={}, width=width)
    return 0


def _source_removed(state: int, bundle: Bundle) -> bool:
    if bundle.scope == "builtin":
        return False
    with ExitStack() as stack:
        try:
            if workspace := bundle.workspace:
                path = Path(workspace["path"])
                parent = None
                for part in path.parts:
                    parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                info = os.fstat(parent)
                if (info.st_dev, info.st_ino) != (workspace["device"], workspace["inode"]):
                    return True
                directory = stack.enter_context(open_private_directory(".sbx", parent))
            else:
                root = stack.enter_context(_locked_root(state))
                images = stack.enter_context(open_private_directory("images", root))
                directory = stack.enter_context(open_private_directory(bundle.scope.split("/")[1], images))
        except FileNotFoundError:
            return True
        return get_entry_info("Containerfile", dir_fd=directory) is None


def _obsolete(state: int, bundle: Bundle) -> bool:
    if any(getattr(bundle, key) != getattr(Bundle, key) for key in ("format", "platform", "abi", "snapshotter")):
        return True
    if _source_removed(state, bundle):
        return True
    for name in dict.fromkeys((*BUILTIN_IMAGES, *bundle.images)):
        record = read_image_record(state, name)
        if record is None or "current" not in record:
            continue
        pin = record["current"]
        _check_pin(name, pin)
        if bundle.bases.get(name, bundle.images.get(name)) != pin:
            return True
        if bundle.trust:
            selected = read_state(state, "images", "trust-" + variant_key(name, pin, bundle.trust))
            if selected is not None:
                _check_variant(name, pin, bundle.trust, selected)
                if selected != bundle.images[name]:
                    return True
    return False


@dataclass(frozen=True)
class Target:
    path: tuple[str, ...]
    directory: tuple[int, ...]
    files: dict[str, tuple[int, ...]]
    used: int | None


def _snapshot(directory: int, path: tuple[str, ...], used: int | None) -> Target:
    files = {name: get_file_version(os.lstat(name, dir_fd=directory)) for name in os.listdir(directory)}
    return Target(path, get_file_version(os.fstat(directory)), files, used)


def _lock_disk(state: int, locks: ExitStack, directory: int, identity: dict, seed: Disk | None = None) -> int:
    device, inode = identity["device"], identity["inode"]
    locked = locks.enter_context(state_lock(f"disk-{device}-{inode}", wait=False, create=False))
    if not os.path.samestat(os.fstat(locked), os.fstat(state)):
        raise ValueError("state directory changed")
    fd = locks.enter_context(seed.open_file() if seed else _immutable_file(directory, DISK_FILE))
    # Keep the block unavailable for boot through the last unlink, not just during inventory.
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    info = os.fstat(fd)
    if (info.st_dev, info.st_ino) != (device, inode):
        raise ValueError("disk changed during verification")
    return fd


def _check_stage(state: int, locks: ExitStack, directory: int, target: Target) -> None:
    sandbox = target.path[-1]
    marker = "seed.json" in target.files
    manifest = "manifest.json" in target.files
    if DISK_FILE not in target.files or target.files.keys() - {DISK_FILE, "seed.json", "manifest.json"}:
        raise ValueError("unexpected staging contents")
    info = os.lstat(DISK_FILE, dir_fd=directory)
    disk = Disk(sandbox, info.st_dev, info.st_ino)
    if marker:
        expected = _encode({"sandbox": sandbox, "disk": disk.identity})
        with _immutable_file(directory, "seed.json") as record:
            if os.read(record, len(expected) + 1) != expected:
                raise ValueError("incorrect preparation owner")
    # Publication writes the manifest, seals the disk, then removes the marker.
    sealed = info.st_mode & 0o777 == 0o400
    if (sealed and not manifest) or (not sealed and not marker):
        raise ValueError("incomplete preparation records")
    fd = _lock_disk(state, locks, directory, disk.identity, None if sealed else disk)
    if manifest:
        expected = _encode(_manifest(_read_bundle(directory), fd))
        with _immutable_file(directory, "manifest.json") as record:
            if os.read(record, len(expected) + 1) != expected:
                raise ValueError("incorrect preparation manifest")
    if sealed:
        require_cache_detached(sandbox, disk.identity)
    else:
        require_detached(disk)


def _targets(state: int, locks: ExitStack, include_current: bool) -> list[Target]:
    targets = []
    for path in _prepared_paths(state):
        with cache_directory(state, *path) as directory:
            before = _snapshot(directory, path, None)
            bundle, identity = _prepared(directory, path)
            if not include_current and not _obsolete(state, bundle):
                continue
            used = last_use(state, bundle.generation, identity)
            _lock_disk(state, locks, directory, identity)
            require_cache_detached("/".join(path[1:]), identity)
            if before != _snapshot(directory, path, None):
                raise ValueError("cache changed during verification")
            targets.append(replace(before, used=used))
    for sandbox in _entries(state, "staging"):
        if not SEED_ID.fullmatch(sandbox):
            continue
        path = ("staging", sandbox)
        with cache_directory(state, *path) as directory:
            before = _snapshot(directory, path, None)
            if not before.files.keys() & {"seed.json", "manifest.json"}:
                continue
            _check_stage(state, locks, directory, before)
            if before != _snapshot(directory, path, None):
                raise ValueError("preparation changed during verification")
            targets.append(before)
    return targets


def _remove(state: int, target: Target) -> None:
    *parts, name = target.path
    with cache_directory(state, *parts) as parent, _directory(name, parent) as directory:
        used = None
        if target.path[0] == "prepared":
            info = os.lstat(DISK_FILE, dir_fd=directory)
            used = last_use(state, name, {"device": info.st_dev, "inode": info.st_ino})
        if _snapshot(directory, target.path, used) != target:
            raise ValueError("cache changed before removal")
        for entry, version in target.files.items():
            if get_file_version(os.lstat(entry, dir_fd=directory)) != version:
                raise ValueError("cache file changed before removal")
            os.unlink(entry, dir_fd=directory)
        os.fsync(directory)
        if not os.path.samestat(os.fstat(directory), os.lstat(name, dir_fd=parent)):
            raise ValueError("cache directory changed before removal")
        os.rmdir(name, dir_fd=parent)
        os.fsync(parent)
        if target.used is not None:
            remove_state(state, "images", "cache-use-" + name)


def prune_caches(include_current: bool, confirm: Callable[[int, int], None]) -> int:
    if not _has_cache():
        return 0
    with _locked_cache() as state, ExitStack() as locks:
        targets = _targets(state, locks, include_current)
    if not targets:
        return 0
    prepared = sum(target.path[0] == "prepared" for target in targets)
    confirm(prepared, len(targets) - prepared)
    with _locked_cache() as state, ExitStack() as locks:
        if targets != _targets(state, locks, include_current):
            raise SystemExit("sbx: cache selection changed during confirmation; retry")
        for target in targets:
            _remove(state, target)
    return len(targets)
