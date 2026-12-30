from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from ..settings import (
    BUILTIN_AGENTS, BUILTIN_IMAGES, get_file_version, image_source, open_private_directory,
    validate_private_permissions, validate_user_name,
)
from ..state import get_entry_info, get_private_root


PACKAGED = Path(__file__).parent / "builtin"
FILE_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*"
COPY = re.compile(rf"COPY ({FILE_NAME}(?:/{FILE_NAME})*) (?:/{FILE_NAME})+/?")


@dataclass(frozen=True)
class Definition:
    recipe: bytes
    parent: str | None
    files: tuple[tuple[str, bytes], ...]

    def build_identity(self, name: str, parent: dict | None) -> str:
        files = [(source, sha256(data).hexdigest()) for source, data in self.files]
        recipe = sha256(self.recipe).hexdigest()
        inputs = ("sbx-build-v1", "linux/arm64", image_source(name), name, recipe, files, parent)
        return sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()

    def pinned_recipe(self, parent: dict | None) -> bytes:
        if parent is None:
            return self.recipe
        source = f"sbx/{self.parent}:latest".encode()
        recipe, count = re.subn(rb"(?m)^([ \t]*FROM )" + source, rb"\1" + parent["stage"].encode(), self.recipe)
        if count != 1:
            raise SystemExit(f"sbx: cannot pin parent {self.parent}")
        return recipe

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


def get_sandbox_root() -> Path:
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or ".." in home.parts:
        raise ValueError("HOME must be an absolute directory")
    if any(path.is_symlink() for path in (home, *home.parents)):
        raise ValueError("HOME must not contain symlinks")
    return _check_directory(get_private_root())


def get_user_images() -> Path:
    return _check_directory(get_sandbox_root() / "images")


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


def workspace_image_name(workspace: Path, device: int, inode: int) -> str:
    # Ordinary stage names allow 63 characters. Bind both the canonical path and this checkout.
    scope = (str(workspace), device, inode)
    return "workspace-" + sha256(json.dumps(scope).encode()).hexdigest()[:48]


def load_workspace_definition(workspace: Path, identity: os.stat_result) -> Definition | None:
    with ExitStack() as stack:
        root = os.open(workspace, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, root)
        if not os.path.samestat(os.fstat(root), identity):
            raise ValueError("workspace changed during capture; retry")
        try:
            directory = os.open(".sbx", os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        except FileNotFoundError:
            return None
        stack.callback(os.close, directory)
        original = os.fstat(directory)
        if get_entry_info("Containerfile", dir_fd=directory) is None:
            return None
        validate_private_permissions(workspace, os.fstat(root))
        validate_private_permissions(".sbx", original)

        def capture(source: str) -> bytes:
            parent = directory
            *parts, filename = source.split("/")
            for part in parts:
                if part not in os.listdir(parent):
                    raise ValueError(f"missing image input {source!r}")
                parent = stack.enter_context(open_private_directory(part, parent))
            if filename not in os.listdir(parent):
                raise ValueError(f"missing image input {source!r}")
            info = os.stat(filename, dir_fd=parent, follow_symlinks=False)
            validate_private_permissions(source, info)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError(f"{source!r} must be a regular file, not a link")
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                if get_file_version(info) != get_file_version(os.fstat(fd)):
                    raise ValueError(f"{source!r} changed during capture; retry")
                data = file.read()
                if len(data) != info.st_size or get_file_version(info) != get_file_version(os.fstat(fd)):
                    raise ValueError(f"{source!r} changed during capture; retry")
                return data

        recipe = capture("Containerfile")
        parent, sources = validate_recipe(recipe)
        files = tuple((source, capture(source)) for source in sources)
        current = os.stat(".sbx", dir_fd=root, follow_symlinks=False)
        if get_file_version(current) != get_file_version(original):
            raise ValueError("workspace .sbx changed during capture; retry")
        return Definition(recipe, parent, files)


def load_definition(name: str) -> Definition:
    if name in BUILTIN_IMAGES:
        root = _check_directory(PACKAGED)
    else:
        validate_user_name(name)
        root = get_user_images()
    if name not in os.listdir(root):
        raise ValueError(f"unknown image {name!r}")
    directory = root / name
    recipe = _read_input(directory, "Containerfile")
    parent, sources = validate_recipe(recipe, can_mount_download_ca=name in BUILTIN_AGENTS)
    files = tuple((source, _read_input(directory, source)) for source in sources)
    return Definition(recipe, parent, files)


def load_builtin(name: str) -> Definition:
    try:
        definition = load_definition(name)
        expected_parent = None if name == "ubuntu" else "ubuntu"
        if definition.parent != expected_parent or definition.files:
            raise ValueError("unexpected packaged parent or COPY inputs")
        return definition
    except (OSError, ValueError) as error:
        raise SystemExit(f"sbx: cannot load packaged image {name}: {error}") from None
