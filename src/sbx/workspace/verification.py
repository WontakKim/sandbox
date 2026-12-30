from collections.abc import Callable
from contextlib import ExitStack, suppress
import os
from pathlib import Path
import re
import stat
from typing import Never

from ..host_cas import HostCAs
from ..image.generations import image_identity, inspect_image, verify_generation
from ..image.trust import current_variant, variant_key
from ..runtime.container import WORKSPACE_SETTINGS, BindMount, Instance, canonical_path, validate_share_runtime
from ..runtime.disk import _invoke
from ..runtime.workspace import Workspace, _check_anchor
from ..state import get_entry_info, get_private_root
from .client import observe
from .targets import verify_image_targets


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


def _matches_live_mount(rows: list[list[bytes]], target: bytes, expected: bytes) -> bool:
    matches = [row for row in rows if len(row) >= 5 and (row[4] == target or row[4].startswith(target + b"/"))]
    if len(matches) != 1:
        return False
    row = matches[0]
    if len(row) < 10 or row[4] != target or row[-4:-2] != [b"-", b"virtiofs"]:
        return False
    return [mode for mode in row[5].split(b",") if mode in (b"ro", b"rw")] == [expected]


def verify_guest_mounts(container: Path, name: str, mounts: tuple[BindMount, ...]) -> None:
    data = observe(container, name, 'exec /usr/bin/cat -- "$1"', ".sbx mount", "/proc/self/mountinfo")
    # Field 6 describes this mount; the shared virtiofs superblock can still be writable.
    rows = [line.split() for line in data.splitlines()]
    if not _matches_live_mount(rows, WORKSPACE_SETTINGS.encode(), b"ro"):
        raise SystemExit(f"sbx: cannot verify a read-only {WORKSPACE_SETTINGS} mount on {name}; "
                         "check the workspace directory and Apple Container version")
    workspaces = [row for row in rows if len(row) >= 5 and row[4] == b"/workspace"]
    if not _matches_live_mount(workspaces, b"/workspace", b"rw"):
        raise SystemExit(f"sbx: cannot verify the writable /workspace mount on {name}")
    # Spaces are the only mountinfo-escaped bytes allowed in these destinations.
    targets = {mount.destination.encode().replace(b" ", br"\040"): mount for mount in mounts}
    allowed = targets.keys() | {b"/workspace", WORKSPACE_SETTINGS.encode()}
    if any(len(row) >= 10 and row[-3] == b"virtiofs" and row[4] not in allowed for row in rows):
        raise SystemExit(f"sbx: unexpected host mount on {name}")
    for target, mount in targets.items():
        expected = b"rw" if mount.is_writable else b"ro"
        if not _matches_live_mount(rows, target, expected):
            raise SystemExit(f"sbx: cannot verify {expected.decode()} mount at {mount.destination} on {name}")
        mode = observe(container, name, 'exec /usr/bin/stat --printf=%f -- "$1"', "mount type", mount.destination)
        check_type = stat.S_ISREG if mount.kind == "file" else stat.S_ISDIR
        if not re.fullmatch(rb"[0-9a-f]{4}", mode) or not check_type(int(mode, 16)):
            raise SystemExit(f"sbx: expected a {mount.kind} mount at {mount.destination} on {name}")


def verify_share_image(container: Path, image: str, instance: Instance) -> None:
    if not instance.mounts:
        return
    verify_image_targets(container, instance)
    verify_image_runtime(container, image, instance)


def verify_image_runtime(container: Path, image: str, instance: Instance) -> None:
    if not instance.mounts:
        return
    stage = instance.generation["stage"]
    row = inspect_image(container, stage)
    identity = image_identity(row, stage, image)
    if identity != instance.generation["identity"]:
        raise SystemExit("sbx: image changed while checking shares; retry")
    try:
        validate_share_runtime(instance.mounts, identity["command"], row["variants"][0]["config"]["config"]["Env"])
    except ValueError as error:
        raise SystemExit(f"sbx: {error}") from None


def verify_launch_images(
    sandbox: str, anchor: dict, image: str, generation: dict, *, base: dict | None = None,
    trust: str | None = None, vm: Workspace | None = None, mounts: tuple[BindMount, ...] = (),
) -> None:
    _check_anchor(anchor)
    ordinary = base if base is not None else generation
    if not re.fullmatch(rf"sbx/{re.escape(image)}:[0-9a-f]{{32}}", ordinary["stage"]):
        raise SystemExit("sbx: invalid workspace image generation")
    pins = [("ubuntu", anchor), (image, generation)]
    fields = {"workload": generation}
    if base is not None:
        if not trust or not re.fullmatch(rf"sbx/sbx-trust:{variant_key(image, base, trust)}-[0-9a-f]{{32}}", generation["stage"]):
            raise SystemExit("sbx: invalid trust generation for workspace image")
        fields["base"] = base
        pins.append((image, base))
    if vm is None:
        reply = _invoke("workspace-images", sandbox, generation=anchor, **fields)
    else:
        reply = vm._native("verify", **fields)
        if reply.pop("state", None) != "running":
            raise SystemExit(f"sbx: unexpected stop for {sandbox}; check sbx stop --force {sandbox}")
        try:
            instance = vm.instance.validate_details(reply.pop("instance", None), for_launch=True, data_disk=vm.disk.path)
        except (OSError, SystemExit):
            raise SystemExit("sbx: cannot verify the workspace VM configuration") from None
        if instance["status"]["state"] != "running":
            raise SystemExit("sbx: cannot confirm the workspace VM and disk attachment")
        vm.disk.verify_file()
    rows = reply.get("images")
    if reply.keys() != {"images"} or not isinstance(rows, dict) or rows.keys() != {pin["stage"] for _, pin in pins}:
        raise SystemExit("sbx: cannot confirm workspace image generations")
    for name, pin in pins:
        stage = pin["stage"]
        row = rows[stage]
        if (not isinstance(row, dict) or not isinstance(row.get("configuration"), dict)
                or row["configuration"].get("name") not in (stage, "docker.io/" + stage)
                or image_identity(row, stage, name) != pin["identity"]):
            raise SystemExit(f"sbx: generation changed for sbx/{name}:latest: {stage}")

    def environment(pin: dict) -> list[str]:
        return rows[pin["stage"]]["variants"][0]["config"]["config"]["Env"]

    if mounts:
        try:
            validate_share_runtime(mounts, generation["identity"]["command"], environment(generation))
        except ValueError as error:
            raise SystemExit(f"sbx: {error}") from None
    if base is not None:
        def get_path(pin: dict) -> str:
            return next(item for item in environment(pin) if item.startswith("PATH="))

        parent = base["identity"]
        child = generation["identity"]
        layers = parent["layers"]
        if (child["layers"][:len(layers)] != layers or child["layers"] == layers
                or child["command"] != parent["command"] or get_path(base) != get_path(generation)):
            raise SystemExit("sbx: trust generation does not match the ordinary image")


def verify_created_generation(
    container: Path, state: int, image: str, base: dict, generation: dict, host_cas: HostCAs | None,
) -> None:
    if host_cas is None or not host_cas.certificates:
        verify_generation(container, image, base)
    elif current_variant(container, state, image, base, host_cas) != generation:
        raise SystemExit("sbx: trust generation changed during creation")
