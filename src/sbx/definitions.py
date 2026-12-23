from collections.abc import Iterator
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from .settings import (
    BUILTIN_IMAGES, get_file_version, open_private_directory, validate_private_permissions, validate_user_name,
)
from .state import read_state


PACKAGED = Path(__file__).parent / "images"
FILE_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*"
COPY = re.compile(rf"COPY ({FILE_NAME}(?:/{FILE_NAME})*) (?:/{FILE_NAME})+/?")


@dataclass(frozen=True)
class Definition:
    recipe: bytes
    parent: str | None
    files: tuple[tuple[str, bytes], ...]

    def get_command(self) -> list[str] | None:
        command = None
        for line in _iter_instructions(self.recipe):
            if line.startswith("CMD "):
                command = json.loads(line.removeprefix("CMD "))
        return command


def _get_parent(source: str) -> str | None:
    if source.startswith("sbx/") and source.endswith(":latest"):
        parent = source.removeprefix("sbx/").removesuffix(":latest")
        if parent not in BUILTIN_IMAGES:
            validate_user_name(parent)
        return parent
    public = re.fullmatch(
        r"([a-z0-9]+(?:[._/-][a-z0-9]+)*)(?::([a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}))?"
        r"(?:@sha256:[0-9a-f]{64})?", source,
    )
    if not public or public[1] in ("scratch", "sha256") or re.fullmatch(r"[0-9a-f]{64}", public[1]):
        raise ValueError("expected a literal public base or sbx/<name>:latest")
    for part in (*public[1].split("/"), (public[2] or "").lower()):
        if part == "sbx" or part.startswith("sbx-"):
            raise ValueError("managed parents must use sbx/<name>:latest")
    return None


def _iter_instructions(recipe: bytes) -> Iterator[str]:
    text = recipe.replace(b"\r\n", b"\n")
    if not re.fullmatch(rb"[\t\n -~]*", text):
        raise ValueError("use plain ASCII Containerfile instructions")
    pending = ""
    for raw in text.decode().split("\n"):
        if pending and not re.match(r"[ \t]+&& [a-zA-Z0-9_/]", raw):
            raise ValueError("expected an indented '&& command' after RUN continuation")
        line = pending + raw.lstrip()
        if line.startswith("RUN ") and line.endswith(" \\"):
            pending = line[:-1]
            continue
        pending = ""
        if "\\" in line or re.match(r"#\s*[\w.-]+\s*=", line):
            raise ValueError("unsupported escape or parser directive")
        if line and not line.startswith("#"):
            yield line.rstrip()
    if pending:
        raise ValueError("unfinished RUN continuation")


def validate_recipe(recipe: bytes, *, can_mount_download_ca: bool = False) -> tuple[str | None, tuple[str, ...]]:
    """Return the managed parent (None for public bases) and relative COPY sources."""
    instructions = _iter_instructions(recipe)
    first = next(instructions, "")
    if not first.startswith("FROM "):
        raise ValueError("expected a literal FROM at the start of Containerfile")
    parent = _get_parent(first.removeprefix("FROM "))
    sources = []
    for line in instructions:
        if match := COPY.fullmatch(line):
            if match[1].lower() in ("containerfile", "containerfile.dockerignore"):
                raise ValueError("COPY cannot select the recipe or its ignore file")
            sources.append(match[1])
            continue
        if can_mount_download_ca and line.startswith("RUN --mount=type=secret,id=sbx-download-ca "):
            line = "RUN " + line.split(" ", 2)[2]
            can_mount_download_ca = False
        if re.match(r"RUN [a-zA-Z0-9_/]", line) and "<<" not in line:
            continue
        if line in ("USER root", "USER sandbox"):
            continue
        if re.fullmatch(r"ENV [a-zA-Z_][a-zA-Z0-9_]*=[a-zA-Z0-9_./:-]+", line):
            continue
        if re.fullmatch(r'CMD \["[a-zA-Z0-9_./-]+"(?:, *"[a-zA-Z0-9_./-]+")*\]', line):
            continue
        raise ValueError(f"unsupported Containerfile instruction: {line.split()[0]!r}")
    return parent, tuple(dict.fromkeys(sources))


def _get_input_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{str(path)!r} must not be a symlink")
    if not path.is_relative_to(PACKAGED):
        validate_private_permissions(path, info)
    return info


def _check_directory(path: Path) -> Path:
    if not stat.S_ISDIR(_get_input_stat(path).st_mode):
        raise ValueError(f"expected a directory, not a file or link: {str(path)!r}")
    return path


def _get_root() -> Path:
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or ".." in home.parts:
        raise ValueError("HOME must be an absolute directory")
    if any(path.is_symlink() for path in (home, *home.parents)):
        raise ValueError("HOME must not contain symlinks")
    return _check_directory(home / ".sandbox")


def _get_user_images() -> Path:
    return _check_directory(_get_root() / "images")


def _read_input(directory: Path, source: str) -> bytes:
    path = directory
    for part in source.split("/"):
        if part not in os.listdir(_check_directory(path)):
            raise ValueError(f"missing image input {source!r}")
        path /= part
    info = _get_input_stat(path)
    if not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and directory.parent != PACKAGED):
        raise ValueError(f"{source!r} must be a regular file, not a link")

    def open_file(filename: str, flags: int) -> int:
        return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_file) as file:
        if get_file_version(info) != get_file_version(os.fstat(file.fileno())):
            raise ValueError(f"{source!r} changed during capture; retry")
        return file.read()


def load_definition(name: str) -> Definition:
    if name in BUILTIN_IMAGES:
        root = _check_directory(PACKAGED)
    else:
        validate_user_name(name)
        root = _get_user_images()
    if name not in os.listdir(root):
        raise ValueError(f"unknown image {name!r}")
    directory = root / name
    recipe = _read_input(directory, "Containerfile")
    parent, sources = validate_recipe(recipe, can_mount_download_ca=name in ("claude", "codex"))
    files = tuple((source, _read_input(directory, source)) for source in sources)
    return Definition(recipe, parent, files)


def _list_image_records() -> dict[str, str]:
    records = {}
    with open_private_directory(_get_root() / "state") as directory:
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
                match read_state(directory, f"image-{name}"):
                    case {"candidate": {"stage": str(), "identity": dict()}}:
                        records[name] = "pending"
                    case {"current": {"stage": str(), "identity": dict()}} as record:
                        records[name] = "pending" if "consumer" in record else "current"
                    case _:
                        raise ValueError("invalid image record")
            except (OSError, ValueError, RecursionError, SystemExit) as error:
                print(f"sbx: cannot read image record {name!r}: {error}", file=sys.stderr)
                records[name] = "invalid"
    return records


def _list_image_tags() -> set[str] | None:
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
        tags = set()
        for row in rows:
            match row:
                case {"configuration": {"name": str(tag)}} if tag:
                    tags.add(tag.removeprefix("docker.io/"))
                case _:
                    raise ValueError("invalid image configuration.name")
        return tags
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired) as error:
        print(f"sbx: warning: cannot list local Container images: {error}", file=sys.stderr)
        return None


def list_images() -> int:
    status = 0
    sources = {}
    try:
        users = sorted(os.listdir(_get_user_images()))
    except FileNotFoundError:
        users = []
    except (OSError, ValueError) as error:
        print(f"sbx: cannot list user images: {error}", file=sys.stderr)
        users = []
        status = 1
    for origin, names in (("packaged", BUILTIN_IMAGES), ("user", users)):
        for name in names:
            try:
                if origin == "user":
                    validate_user_name(name)
                load_definition(name)
            except (OSError, ValueError) as error:
                print(f"sbx: invalid {origin} image {name!r}: {error}", file=sys.stderr)
                status = 1
                continue
            sources[name] = origin
    try:
        records = _list_image_records()
    except FileNotFoundError:
        records = {}
    except (OSError, ValueError) as error:
        print(f"sbx: cannot list image records: {error}", file=sys.stderr)
        status = 1
        records = dict.fromkeys(sources, "invalid")
    for name, record in records.items():
        if record == "invalid":
            status = 1
        else:
            sources.setdefault(name, "recorded")

    tags = _list_image_tags()
    rows = [("NAME", "SOURCE", "STATUS")]
    for name, source in sources.items():
        record = records.get(name)
        if record == "pending":
            state = "pending"
        elif record == "invalid" or tags is None:
            state = "unknown"
        elif f"sbx/{name}:latest" in tags:
            state = "built"
        else:
            state = "missing" if record else "not built"
        rows.append((name, source, state))
    name_width = max(len(name) for name, _, _ in rows)
    source_width = max(len(source) for _, source, _ in rows)
    for name, source, state in rows:
        print(f"{name:<{name_width}}  {source:<{source_width}}  {state}")
    return status
