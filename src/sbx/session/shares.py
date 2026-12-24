from dataclasses import dataclass
import os
from pathlib import Path
import re
import socket
import stat

from ..image.definitions import FILE_NAME
from ..runtime.container import BindMount
from ..settings import get_file_version, open_private_directory, validate_private_permissions
from .verification import contains_directory


SOURCES = {
    "ssh": {"known_hosts": (".ssh/known_hosts", "file", True)},
    "claude": {
        "instructions": (".claude/CLAUDE.md", "file", True),
        "rules": (".claude/rules", "directory", True),
        "agents": (".claude/agents", "directory", True),
        "settings": (".claude/settings.json", "file", False),
    },
    "codex": {"instructions": (".codex/AGENTS.md", "file", True)},
}


def validate_share_settings(defaults: dict) -> None:
    if not isinstance(defaults, dict):
        raise ValueError("expected a mapping for share settings")
    for section, sources in SOURCES.items():
        fields = sources.keys() | {"forward_agent" if section == "ssh" else "skills"}
        options = defaults.get(section, {})
        if not isinstance(options, dict) or options.keys() - fields:
            raise ValueError(f"expected a mapping for {section} with only {', '.join(sorted(fields))}")
        for key, value in options.items():
            if key == "skills":
                if value != ["*"] and (
                    not isinstance(value, list)
                    or not all(isinstance(name, str) and re.fullmatch(FILE_NAME, name) for name in value)
                    or len(set(map(str.casefold, value))) != len(value)
                ):
                    raise ValueError(f"expected unique skill names or ['*'] for {section}.skills")
            elif not isinstance(value, bool):
                raise ValueError(f"expected a boolean for {section}.{key}")


@dataclass(frozen=True)
class Shares:
    """Recapture before start or reuse: device/inode pairs identify the live bind roots, not their contents."""

    mounts: tuple[BindMount, ...] = ()
    mount_ids: tuple[tuple[int, int], ...] = ()
    agent: tuple[str, int, int] | None = None

    @property
    def forward_agent(self) -> bool:
        return self.agent is not None


def _capture_agent(workspace: os.stat_result) -> tuple[str, int, int]:
    path = os.environ.get("SSH_AUTH_SOCK", "")
    try:
        info = _get_source(Path(path), "socket", workspace)
        if not info:
            raise ValueError
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(path)
        return path, info.st_dev, info.st_ino
    except (OSError, ValueError):
        raise ValueError(
            "ssh.forward_agent requires SSH_AUTH_SOCK pointing to your live Unix socket outside the workspace"
        ) from None


def _check_directory(path: str, parent: int | None = None) -> None:
    with open_private_directory(path, parent) as directory:
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _check_directory(name, directory)
            else:
                validate_private_permissions(name, info)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_mode & stat.S_IRUSR:
                    raise ValueError("expected a readable regular file without links")


def _get_source(path: Path, kind: str, workspace: os.stat_result) -> os.stat_result | None:
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("HOME must be an absolute directory without traversal")
    try:
        for parent in reversed(path.parents):
            info = os.stat(parent, follow_symlinks=False)
            if os.path.samestat(workspace, info):
                raise ValueError(f"{path.name} overlaps the writable workspace")
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{path.name} requires real directories without links")
            if info.st_uid == 0 and not parent.is_relative_to(Path.home()):
                if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                    raise ValueError(f"{path.name} requires trusted parent directories")
                continue
            validate_private_permissions(path.name, info)
            if not info.st_mode & stat.S_IXUSR:
                raise ValueError(f"cannot access {path.name}")
        info = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if kind == "socket":
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("invalid agent socket")
        return info
    validate_private_permissions(path.name, info)
    if not info.st_mode & stat.S_IRUSR:
        raise ValueError(f"cannot read {path.name}")
    if kind == "directory":
        if os.path.samestat(workspace, info):
            raise ValueError(f"{path.name} overlaps the writable workspace")
        if not stat.S_ISDIR(info.st_mode) or not info.st_mode & stat.S_IXUSR:
            raise ValueError(f"{path.name} must be a directory without links")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"{path.name} must be a regular file without links")
    return info


def _skill_mounts(home: Path, tool: str, options: dict, workspace: os.stat_result) -> list[BindMount]:
    selected = options.get("skills", ["*"])
    if not selected:
        return []
    root = ".claude/skills" if tool == "claude" else ".agents/skills"
    directory = home / root
    available = set()
    if _get_source(directory, "directory", workspace):
        with open_private_directory(directory) as skills:
            available = set(os.listdir(skills))
    names = available if selected == ["*"] else selected
    mounts = []
    for name in sorted(names):
        source = directory / name
        if name in available and stat.S_ISREG(source.lstat().st_mode) and selected == ["*"]:
            continue
        if name not in available or not _get_source(source / "SKILL.md", "file", workspace):
            if selected != ["*"]:
                raise ValueError(f"{tool}.skills requires ~/{root}/{name}/SKILL.md")
            continue
        if not re.fullmatch(FILE_NAME, name):
            raise ValueError(f"unsafe skill directory name under ~/{root}")
        mounts.append(BindMount(str(source), f"/home/sandbox/{root}/{name}", "directory"))
    if "skills" in options and not mounts:
        raise ValueError(f"{tool}.skills requires user skills in ~/{root}")
    return mounts


def _select_mounts(defaults: dict, tool: str, identity: os.stat_result) -> list[BindMount]:
    if not os.environ.get("HOME"):
        raise ValueError("set HOME to an absolute directory to share host files")
    home = Path.home()
    mounts = []
    for section, sources in SOURCES.items():
        if section not in ("ssh", tool):
            continue
        options = defaults.get(section, {})
        for key, (relative, kind, is_default) in sources.items():
            if not options.get(key, is_default):
                continue
            source = home / relative
            if not _get_source(source, kind, identity):
                if key in options:
                    raise ValueError(f"{section}.{key} requires ~/{relative}")
                continue
            mounts.append(BindMount(str(source), f"/home/sandbox/{relative}", kind))
        if section != "ssh":
            mounts.extend(_skill_mounts(home, tool, options, identity))
    return mounts


def capture_shares(defaults: dict, command: list[str], workspace: Path, *, use_config: bool) -> Shares:
    """Use the verified generation's command and the resolved workspace, not a requested image name."""
    if not use_config:
        return Shares()
    validate_share_settings(defaults)
    identity = workspace.stat()
    mounts = _select_mounts(defaults, os.path.basename(command[0]), identity)
    checked = {}
    for mount in mounts:
        if mount.kind != "directory":
            continue
        info = os.lstat(mount.source)
        if contains_directory(info, workspace):
            raise ValueError(f"{mount.destination} overlaps the writable workspace")
        checked[mount] = get_file_version(info)
        try:
            _check_directory(mount.source)
        except (OSError, ValueError, RecursionError):
            raise ValueError(f"{mount.destination} requires readable, privately owned files without links") from None
    agent = _capture_agent(identity) if defaults.get("ssh", {}).get("forward_agent") else None
    mount_ids = []
    for mount in mounts:
        info = _get_source(Path(mount.source), mount.kind, identity)
        if not info or (mount in checked and get_file_version(info) != checked[mount]):
            raise ValueError(f"{mount.destination} changed during capture; retry")
        mount_ids.append((info.st_dev, info.st_ino))
    return Shares(tuple(mounts), tuple(mount_ids), agent)
