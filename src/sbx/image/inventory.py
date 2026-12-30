from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from rich import filesize

from ..diagnostics import write_diagnostic
from ..settings import BUILTIN_IMAGES, image_source, is_workspace_image, open_private_directory, validate_user_name
from ..state import check_private_file, get_entry_info
from .definitions import (
    Definition, get_sandbox_root, get_user_images, load_workspace_definition, workspace_image_name,
)
from .generations import image_identity, read_image_record
from .selection import load_build_definition


def _building_images(state: int) -> set[str]:
    building = set()
    if get_entry_info("locks", dir_fd=state) is None:
        return building
    with open_private_directory("locks", state) as directory:
        if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
            raise PermissionError("locks directory must have mode 0700")
        for filename in sorted(os.listdir(directory)):
            if match := re.fullmatch(r"building-([a-z0-9-]+)\.lock", filename):
                fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                try:
                    check_private_file(fd)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        building.add(match[1])
                finally:
                    os.close(fd)
    return building


def _list_image_records(workspace_name: str | None) -> tuple[dict[str, dict | None], set[str]]:
    records = {}
    with (open_private_directory(get_sandbox_root(), check_entries=False) as root,
          open_private_directory("state", root) as state):
        if stat.S_IMODE(os.fstat(state).st_mode) != 0o700:
            raise PermissionError("state directory must have mode 0700")
        building = _building_images(state)
        if get_entry_info("images", dir_fd=state) is None:
            return records, building
        with open_private_directory("images", state) as directory:
            if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
                raise PermissionError("images directory must have mode 0700")
            for filename in sorted(os.listdir(directory)):
                record_name = re.fullmatch(r"image-(.+)\.json", filename)
                if not record_name:
                    continue
                name = record_name[1]
                try:
                    if is_workspace_image(name):
                        if name != workspace_name:
                            continue
                    elif name not in BUILTIN_IMAGES:
                        validate_user_name(name)
                    records[name] = read_image_record(state, name)
                except (OSError, ValueError, RecursionError, SystemExit) as error:
                    write_diagnostic(f"sbx: cannot read image record {name!r}: {error}")
                    records[name] = None
    return records, building


def _list_image_tags() -> dict[str, dict | None] | None:
    try:
        container = shutil.which("container")
        if not container:
            raise FileNotFoundError("container not found on PATH")
        result = subprocess.run(
            [container, "image", "list", "--format", "json"], stdin=subprocess.DEVNULL,
            capture_output=True, timeout=3,
        )
        if result.returncode:
            raise OSError(result.stderr.decode(errors="replace").strip() or f"exit status {result.returncode}")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list):
            raise ValueError("expected a JSON array")
        tags = {}
        for row in rows:
            match row:
                case {"configuration": {"name": str(tag)}} if tag:
                    tag = tag.removeprefix("docker.io/")
                    # Duplicate tags establish presence but not which metadata to show.
                    tags[tag] = None if tag in tags else row
                case _:
                    raise ValueError("invalid image configuration.name")
        return tags
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as error:
        write_diagnostic(f"sbx: warning: cannot list local Container images: {error}", is_warning=True)
        return None


def _format_created(created: object, now: datetime) -> str:
    # OCI creation times are RFC 3339; fromisoformat alone accepts partial times.
    if not isinstance(created, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:[0-5]\d)", created,
    ):
        return "?"
    try:
        elapsed = now - datetime.fromisoformat(created)
    except ValueError:
        return "?"
    if elapsed.days < 0:
        return "?"
    for count, unit in (
        (elapsed.days, "day"), (elapsed.seconds // 3600, "hour"), (elapsed.seconds // 60, "minute"),
    ):
        if count:
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return "Just now"


def _image_metadata(tags: dict[str, dict | None] | None, tag: str, now: datetime) -> tuple[str, str]:
    if tags is None:
        return "?", "?"
    if tag not in tags:
        return "-", "-"
    row = tags[tag]
    if row is None or not isinstance(row.get("variants"), list):
        return "?", "?"
    matches = []
    for variant in row["variants"]:
        match variant:
            case {"platform": {"os": "linux", "architecture": "arm64"} as platform}:
                if platform.get("variant", "v8") == "v8":
                    matches.append(variant)
    if len(matches) != 1:
        return "?", "?"
    variant = matches[0]
    size = variant.get("size")
    # Bound the byte count before decimal conversion and exclude JSON booleans.
    size_text = "?"
    if type(size) is int and 0 <= size < 2**63:
        size_text = filesize.decimal(size).replace("kB", "KB")
    config = variant.get("config")
    created = config.get("created") if isinstance(config, dict) else None
    return size_text, _format_created(created, now)


def _verified_generation(name: str, record: dict, tags: dict[str, dict | None]) -> dict | None:
    if set(record) != {"current", "inputs"}:
        return None
    generation = record["current"]
    stage = generation.get("stage")
    if not isinstance(stage, str) or not re.fullmatch(rf"sbx/{name}:[0-9a-f]{{32}}", stage):
        return None
    for reference in (stage, f"sbx/{name}:latest"):
        try:
            identity = image_identity(tags.get(reference), reference, name)
        except SystemExit:
            return None
        if generation != {"stage": stage, "identity": identity}:
            return None
    return generation


def get_image_inventory(*, include_metadata: bool = False) -> tuple[list[tuple[str, ...]], int]:
    status = 0
    definitions: dict[str, Definition | None] = {}
    try:
        users = sorted(os.listdir(get_user_images()))
    except FileNotFoundError:
        users = []
    except (OSError, ValueError) as error:
        write_diagnostic(f"sbx: cannot list global images: {error}")
        users = []
        status = 1
    for origin, names in (("builtin", BUILTIN_IMAGES), ("global", users)):
        for name in names:
            try:
                if origin == "global":
                    validate_user_name(name)
                definitions[name] = load_build_definition(name)
            except (OSError, ValueError, SystemExit) as error:
                write_diagnostic(f"sbx: invalid {origin} image {name!r}: {error}")
                status = 1
    workspace_name = None
    invalid_workspace = False
    try:
        workspace = Path.cwd()
        identity = workspace.stat()
        if workspace != Path.home() and (definition := load_workspace_definition(workspace, identity)):
            workspace_name = workspace_image_name(workspace, identity.st_dev, identity.st_ino)
            definitions[workspace_name] = definition
    except (OSError, ValueError) as error:
        invalid_workspace = True
        write_diagnostic(f"sbx: invalid workspace image .sbx/Containerfile: {error}")
        status = 1
    building = set()
    try:
        records, building = _list_image_records(workspace_name)
    except FileNotFoundError:
        records = {}
    except (OSError, ValueError) as error:
        write_diagnostic(f"sbx: cannot list image records: {error}")
        status = 1
        records = dict.fromkeys(definitions)
    tags = _list_image_tags()
    verified = {}
    for name, record in records.items():
        if record is None:
            status = 1
            continue
        if name not in BUILTIN_IMAGES and name not in users:
            definitions.setdefault(name, None)
        if tags is not None:
            verified[name] = _verified_generation(name, record, tags)

    def image_status(name: str) -> str:
        if name in building:
            return "building"
        if tags is None:
            return "unknown"
        if name not in records:
            return "unknown" if f"sbx/{name}:latest" in tags else "not built"
        if not verified.get(name):
            return "unknown"
        definition = definitions.get(name)
        if definition is None:
            # Global images remain runnable without their original build directory.
            return "ready" if name not in BUILTIN_IMAGES else "unknown"
        parent = None
        if definition.parent:
            parent = verified.get(definition.parent)
            if parent is None:
                return "unknown"
            if definition.parent in BUILTIN_IMAGES:
                parent_status = image_status(definition.parent)
                if parent_status != "ready":
                    return parent_status
        return "ready" if records[name]["inputs"] == definition.build_identity(name, parent) else "outdated"

    now = datetime.now(UTC)
    rows = []
    for name in definitions:
        row = ("workspace" if name == workspace_name else name, image_source(name), image_status(name))
        if include_metadata:
            row += _image_metadata(tags, f"sbx/{name}:latest", now)
        rows.append(row)
    if invalid_workspace:
        rows.append(("workspace", "workspace", "unknown") + (("?", "?") if include_metadata else ()))
    return rows, status
