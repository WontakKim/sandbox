from datetime import UTC, datetime
import json
import os
import re
import shutil
import stat
import subprocess

from rich import filesize

from ..diagnostics import write_diagnostic
from ..settings import BUILTIN_IMAGES, open_private_directory, validate_user_name
from .definitions import get_sandbox_root, get_user_images, load_definition
from .generations import read_image_status


def _list_image_records() -> dict[str, str]:
    records = {}
    with open_private_directory(get_sandbox_root() / "state") as directory:
        if stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
            raise PermissionError("state directory must have mode 0700")
        for filename in sorted(os.listdir(directory)):
            record_name = re.fullmatch(r"image-(.+)\.json", filename)
            if not record_name:
                continue
            name = record_name[1]
            try:
                if name not in BUILTIN_IMAGES:
                    validate_user_name(name)
                records[name] = read_image_status(directory, name)
            except (OSError, ValueError, RecursionError, SystemExit) as error:
                write_diagnostic(f"sbx: cannot read image record {name!r}: {error}")
                records[name] = "invalid"
    return records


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


def get_image_inventory(*, include_metadata: bool = False) -> tuple[list[tuple[str, ...]], int]:
    status = 0
    sources = {}
    try:
        users = sorted(os.listdir(get_user_images()))
    except FileNotFoundError:
        users = []
    except (OSError, ValueError) as error:
        write_diagnostic(f"sbx: cannot list user images: {error}")
        users = []
        status = 1
    for origin, names in (("packaged", BUILTIN_IMAGES), ("user", users)):
        for name in names:
            try:
                if origin == "user":
                    validate_user_name(name)
                load_definition(name)
            except (OSError, ValueError) as error:
                write_diagnostic(f"sbx: invalid {origin} image {name!r}: {error}")
                status = 1
                continue
            sources[name] = origin
    try:
        records = _list_image_records()
    except FileNotFoundError:
        records = {}
    except (OSError, ValueError) as error:
        write_diagnostic(f"sbx: cannot list image records: {error}")
        status = 1
        records = dict.fromkeys(sources, "invalid")
    for name, record in records.items():
        if record == "invalid":
            status = 1
        else:
            sources.setdefault(name, "recorded")

    tags = _list_image_tags()
    now = datetime.now(UTC)
    rows = []
    for name, source in sources.items():
        record = records.get(name)
        tag = f"sbx/{name}:latest"
        if record == "pending":
            state = "pending"
        elif record == "invalid" or tags is None:
            state = "unknown"
        elif tag in tags:
            state = "built"
        else:
            state = "missing" if record else "not built"
        row = (name, source, state)
        if include_metadata:
            row += _image_metadata(tags, tag, now)
        rows.append(row)
    return rows, status
