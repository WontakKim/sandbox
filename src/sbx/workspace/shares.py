from contextlib import ExitStack, suppress
from dataclasses import dataclass
import fcntl
from itertools import pairwise
import json
import os
from pathlib import Path
import re
import socket
import stat

from ..diagnostics import write_diagnostic
from ..image.definitions import FILE_NAME
from ..runtime.container import BindMount, canonical_path, validate_share_destination, validate_share_runtime
from ..settings import get_file_version, open_private_directory, validate_private_permissions
from ..state import get_entry_info, get_private_root, read_state, state_lock, write_state
from ..terminal import escape_controls
from .verification import contains_directory


FileIdentity = tuple[int, int]

MAX_SOURCE_LINKS = 40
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


@dataclass(frozen=True)
class ShareEntry:
    source: str
    destination: str
    writable: bool

    @property
    def path(self) -> Path:
        return Path.home() / self.source[2:] if self.source.startswith("~/") else Path(self.source)


def parse_shares(entries: object) -> tuple[ShareEntry, ...]:
    if not isinstance(entries, list):
        raise ValueError("expected a list for share")
    shares = []
    for index, entry in enumerate(entries, 1):
        if isinstance(entry, str):
            entry = {"source": entry}
        if not isinstance(entry, dict) or entry.keys() - {"source", "target", "writable"}:
            raise ValueError(f"share {index}: expected a path or a mapping with only source, target and writable")
        source = entry.get("source")
        target = entry.get("target", source)
        if not isinstance(source, str) or not isinstance(target, str):
            raise ValueError(f"share {index}: expected a source path and an optional target path")
        if (not source.startswith(("/", "~/")) or not source.isprintable() or source != source.rstrip()
                or any(char in source for char in ":,=\\$*?[]")
                or any(part in ("", ".", "..") for part in source.split("/")[1:])):
            raise ValueError(f"share {index}: expected a literal source starting with / or ~/")
        destination = "/home/sandbox" + target[1:] if target.startswith("~/") else target
        try:
            validate_share_destination(destination)
        except ValueError as error:
            raise ValueError(f"share {index}: invalid target: {error}") from None
        writable = entry.get("writable", False)
        if not isinstance(writable, bool):
            raise ValueError(f"share {index}: expected a boolean for writable")
        shares.append(ShareEntry(source, destination, writable))
    for paths in ([entry.source for entry in shares], [entry.destination for entry in shares]):
        ordered = sorted(path + "/" for path in paths)
        if any(child.startswith(parent) for parent, child in pairwise(ordered)):
            raise ValueError("share sources and targets must not repeat or nest")
    return tuple(sorted(shares, key=lambda entry: entry.destination))


def validate_share_settings(defaults: dict) -> tuple[ShareEntry, ...]:
    if not isinstance(defaults, dict):
        raise ValueError("expected a mapping for share settings")
    for section, sources in SOURCES.items():
        fields = sources.keys() | {"forward_agent" if section == "ssh" else "skills"}
        if section == "claude":
            fields.add("sessions")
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
    return parse_shares(defaults.get("share", []))


@dataclass(frozen=True)
class ShareGrant:
    source: str
    mount: BindMount
    identity: FileIdentity
    hops: tuple[FileIdentity, ...]


@dataclass(frozen=True)
class Shares:
    """Recapture before start or reuse: device/inode pairs identify the live bind roots, not their contents."""

    mounts: tuple[BindMount, ...] = ()
    mount_ids: tuple[FileIdentity, ...] = ()
    agent: tuple[str, int, int] | None = None
    additional_sources: tuple[str, ...] = ()
    additional_hops: tuple[tuple[FileIdentity, ...], ...] = ()
    builtin_hops: tuple[tuple[FileIdentity, ...], ...] = ()
    mac_grants: tuple[ShareGrant, ...] = ()
    pending_history: BindMount | None = None

    @property
    def additional(self) -> tuple[ShareGrant, ...]:
        start = len(self.mounts) - len(self.additional_sources)
        return tuple(ShareGrant(*fields) for fields in zip(
            self.additional_sources, self.mounts[start:], self.mount_ids[start:], self.additional_hops, strict=True,
        ))

    @property
    def forward_agent(self) -> bool:
        return self.agent is not None

    @property
    def agent_socket(self) -> str | None:
        return self.agent[0] if self.agent else None


def _capture_agent(workspace: os.stat_result) -> tuple[str, int, int]:
    path = os.environ.get("SSH_AUTH_SOCK", "")
    try:
        source = _get_source(Path(path), "socket", workspace)
        if not source:
            raise ValueError
        info = source.info
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(path)
        return path, info.st_dev, info.st_ino
    except (OSError, ValueError):
        raise ValueError(
            "ssh.forward_agent requires SSH_AUTH_SOCK pointing to your live Unix socket outside the workspace"
        ) from None


def _check_transcript(directory: int, name: str, info: os.stat_result, cwd: str) -> None:
    def open_file(path: str, flags: int) -> int:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)

    # A bounded prefix of a session log can disprove a match, never establish ownership.
    with open(name, "rb", opener=open_file) as file:
        if get_file_version(os.fstat(file.fileno())) != get_file_version(info):
            raise ValueError("transcript changed during capture")
        for line in file.read(64 * 1024).splitlines():
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(record, dict) and "cwd" in record and record["cwd"] not in (cwd, "/workspace"):
                raise ValueError("conflicting transcript cwd")


def _check_link(name: str, info: os.stat_result) -> None:
    if info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError(f"{name} requires links owned by you without hard links")


def _check_directory(
    path: str, expected: os.stat_result, parent: int | None = None, *,
    allow_links: bool = False, cwd: str | None = None,
) -> None:
    with open_private_directory(path, parent) as directory:
        if not os.path.samestat(expected, os.fstat(directory)):
            raise ValueError("directory changed during capture; retry")
        for name in os.listdir(directory):
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _check_directory(name, info, directory, allow_links=allow_links)
            elif allow_links and stat.S_ISLNK(info.st_mode):
                _check_link(name, info)
            else:
                validate_private_permissions(name, info)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_mode & stat.S_IRUSR:
                    raise ValueError("expected a readable regular file without links")
                if cwd and name.endswith(".jsonl"):
                    _check_transcript(directory, name, info, cwd)


@dataclass(frozen=True)
class ResolvedSource:
    path: Path
    info: os.stat_result
    # Includes links and directories traversed before '..', not just ancestors of the final path.
    hops: tuple[FileIdentity, ...]
    parent_id: FileIdentity | None = None

    @property
    def identity(self) -> FileIdentity:
        return self.info.st_dev, self.info.st_ino


class _BrokenLink(ValueError):
    pass


def _get_source(
    path: Path, kind: str, workspace: os.stat_result, *,
    follow_links: bool = False, history: os.stat_result | None = None, marker_for: str | None = None,
) -> ResolvedSource | None:
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("HOME must be an absolute directory without traversal")
    home = Path.home()
    private = get_entry_info(get_private_root()) if kind == "share" else None
    name = escape_controls(path.name)
    link_root = None
    if marker_for is not None:
        # SKILL.md must resolve within the skill even when mounted under a different guest name.
        name = f"{escape_controls(marker_for)}/{name}"
        link_root = path.parent
    parent = Path("/")
    parent_id = None
    links = 0
    hops = []
    # Don't normalize away directories before '..': a writable hop can redirect the rest of the path.
    pending = [(part, False) for part in reversed(path.parts)]
    while pending:
        part, in_target = pending.pop()
        if part == ".." and parent == link_root:
            raise ValueError(f"{name} must stay inside the skill directory")
        source = parent.parent if part == ".." else parent / part
        try:
            info = os.stat(source, follow_symlinks=False)
        except FileNotFoundError:
            if in_target:
                raise _BrokenLink(f"{name} has a broken symbolic link") from None
            return None
        except OSError as error:
            raise ValueError(f"cannot check {name}: {error.strerror}") from None
        hops.append((info.st_dev, info.st_ino))
        if private and os.path.samestat(private, info):
            raise ValueError(f"{name} overlaps private state (~/.sbx)")
        if follow_links and stat.S_ISLNK(info.st_mode) and not home.is_relative_to(source):
            _check_link(name, info)
            links += 1
            if links > MAX_SOURCE_LINKS:
                raise _BrokenLink(f"{name} has a symbolic link loop or too many links")
            try:
                target = os.readlink(source)
            except OSError as error:
                raise ValueError(f"cannot read link for {name}: {error.strerror}") from None
            if link_root is not None and (target.startswith("/") or not parent.is_relative_to(link_root)):
                raise ValueError(f"{name} requires relative links inside the skill directory")
            if target.startswith("/"):
                parent = Path("/")
            pending.extend((piece, True) for piece in reversed(target.split("/")))
            continue
        if os.path.samestat(workspace, info):
            raise ValueError(f"{name} overlaps the writable workspace")
        if history and os.path.samestat(history, info):
            raise ValueError(f"{name} overlaps writable project history (claude.sessions)")
        if not pending:
            break
        parent = source
        parent_id = hops[-1]
        if not stat.S_ISDIR(info.st_mode):
            if in_target:
                raise _BrokenLink(f"{name} has a broken symbolic link")
            raise ValueError(f"{name} requires real directories without links")
        if info.st_uid == 0 and not parent.is_relative_to(home):
            if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                raise ValueError(f"{name} requires trusted parent directories")
            continue
        validate_private_permissions(name, info)
        if not info.st_mode & stat.S_IXUSR:
            raise ValueError(f"cannot access {name}")
        if kind == "transcripts" and parent.is_relative_to(home) and canonical_path(parent) != parent:
            raise ValueError("claude.sessions requires parent directories without aliases")
    if kind == "socket":
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("invalid agent socket")
        return ResolvedSource(source, info, tuple(hops[:-1]), parent_id)
    validate_private_permissions(name, info)
    if not info.st_mode & stat.S_IRUSR:
        raise ValueError(f"cannot read {name}")
    if kind in ("directory", "transcripts") or (kind == "share" and stat.S_ISDIR(info.st_mode)):
        if not stat.S_ISDIR(info.st_mode) or not info.st_mode & stat.S_IXUSR:
            raise ValueError(f"{name} must be a searchable directory")
        if kind == "transcripts" and (not info.st_mode & stat.S_IWUSR or canonical_path(path) != path):
            raise ValueError("claude.sessions requires writable directories without aliases")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"{name} must be a regular file without hard links")
    return ResolvedSource(source, info, tuple(hops[:-1]), parent_id)


def resolve_share(
    entry: ShareEntry, workspace: os.stat_result, *, history: os.stat_result | None = None,
) -> tuple[BindMount, ResolvedSource]:
    """Resolve one grant's root. Only capture_shares checks the tree and the other selected grants."""
    resolved = _get_source(entry.path, "share", workspace, follow_links=not entry.writable, history=history)
    if not resolved:
        raise ValueError(f"share source for {entry.destination} does not exist")
    source, info = resolved.path, resolved.info
    if stat.S_ISDIR(info.st_mode) and contains_directory(info, Path.home()):
        raise ValueError(f"share at {entry.destination} overlaps private state (~/.sbx)")
    if entry.writable:
        if not info.st_mode & stat.S_IWUSR or not os.access(source, os.W_OK):
            raise ValueError(f"share source for {entry.destination} must be writable by you")
        # On case-insensitive APFS even a regular file's leaf spelling can alias another name.
        if hasattr(fcntl, "F_GETPATH"):
            fd = os.open(source, os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")
                if not os.path.samestat(info, os.fstat(fd)) or os.fsdecode(actual) != str(source):
                    raise ValueError(f"writable share at {entry.destination} requires a canonical source")
            finally:
                os.close(fd)
    kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
    return BindMount(str(source), entry.destination, kind, writable=entry.writable), resolved


@dataclass(frozen=True)
class ShareRequest:
    selected: tuple[ShareGrant, ...]
    authorized: tuple[ShareGrant, ...]

    def project_grants(self) -> tuple[ShareGrant, ...]:
        destinations = {grant.mount.destination for grant in self.authorized}
        return tuple(grant for grant in self.selected if grant.mount.destination not in destinations)


def capture_share_request(host: dict, project: dict, workspace: os.stat_result) -> ShareRequest:
    def capture(entry: ShareEntry) -> ShareGrant:
        mount, source = resolve_share(entry, workspace)
        return ShareGrant(entry.source, mount, source.identity, source.hops)

    configured = {entry.destination: entry for entry in parse_shares(host.get("share", []))}
    entries = parse_shares(project["share"]) if "share" in project else configured.values()
    try:
        selected = tuple(capture(entry) for entry in entries)
    except (OSError, ValueError) as error:
        raise SystemExit(f"sbx: cannot verify host shares: {error}") from None
    if "share" not in project:
        return ShareRequest(selected, selected)
    authorized = []
    for grant in selected:
        mac = configured.get(grant.mount.destination)
        if mac and (mac.writable or not grant.mount.is_writable):
            # An unavailable, overridden Mac source cannot authorize a project request.
            with suppress(OSError, ValueError):
                original = capture(mac)
                if original.identity == grant.identity and original.mount.kind == grant.mount.kind:
                    authorized.append(original)
    return ShareRequest(selected, tuple(authorized))


def _check_source_conflicts(mounts: dict[BindMount, ResolvedSource]) -> None:
    roots = {}
    file_modes = {}
    for mount, source in mounts.items():
        # Container exports regular files through their parent directory.
        if mount.kind == "file" and file_modes.setdefault(source.parent_id, mount.is_writable) != mount.is_writable:
            raise ValueError("shared files in the same host directory must have the same access")
        previous = roots.get(source.identity)
        if previous and (mount.is_additional or previous.is_additional):
            raise ValueError(f"share at {mount.destination} repeats an existing host source")
        roots[source.identity] = mount
    for mount, source in mounts.items():
        for hop in source.hops:
            parent = roots.get(hop)
            if parent and parent != mount and (mount.is_additional or parent.is_additional):
                raise ValueError(f"share sources for {mount.destination} and {parent.destination} overlap")


def _read_only_mount(source: Path, relative: str, kind: str) -> BindMount:
    try:
        return BindMount(str(source), f"/home/sandbox/{relative}", kind)
    except ValueError:
        raise ValueError(f"~/{relative} resolves to an invalid bind mount path") from None


def _skill_mounts(
    home: Path, tool: str, options: dict, workspace: os.stat_result, history: os.stat_result | None,
) -> dict[BindMount, ResolvedSource]:
    selected = options.get("skills", ["*"])
    if not selected:
        return {}
    should_discover = selected == ["*"]
    root = ".claude/skills" if tool == "claude" else ".agents/skills"
    directory = home / root
    available = set()
    if resolved := _get_source(directory, "directory", workspace, follow_links=True, history=history):
        try:
            with open_private_directory(resolved.path) as skills:
                if not os.path.samestat(resolved.info, os.fstat(skills)):
                    raise ValueError
                for name in os.listdir(skills):
                    if should_discover:
                        info = os.stat(name, dir_fd=skills, follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode):
                            continue
                    available.add(name)
        except (OSError, ValueError):
            raise ValueError(f"cannot verify ~/{root}; check permissions and retry") from None
    names = available if should_discover else selected
    mounts = {}
    for name in sorted(names):
        if name not in available:
            raise ValueError(f"{tool}.skills requires ~/{root}/{name}/SKILL.md")
        try:
            skill = _get_source(directory / name, "directory", workspace, follow_links=True, history=history)
            if not skill or skill.hops[:len(resolved.hops) + 1] != (*resolved.hops, resolved.identity):
                raise ValueError(f"~/{root} changed during capture; retry")
            marker = _get_source(
                skill.path / "SKILL.md", "file", workspace, follow_links=True, history=history, marker_for=name,
            )
        except _BrokenLink as error:
            if not should_discover:
                raise
            write_diagnostic(f"sbx: skipping {tool} skill: {error}", is_warning=True)
            continue
        if not marker:
            if not should_discover:
                raise ValueError(f"{tool}.skills requires ~/{root}/{name}/SKILL.md")
            continue
        if not re.fullmatch(FILE_NAME, name):
            raise ValueError(f"unsafe skill directory name under ~/{root}")
        mounts[_read_only_mount(skill.path, f"{root}/{name}", "directory")] = skill
    if "skills" in options and not mounts:
        raise ValueError(f"{tool}.skills requires user skills in ~/{root}")
    return mounts


def _select_mounts(
    defaults: dict, tool: str, identity: os.stat_result, history: os.stat_result | None,
) -> dict[BindMount, ResolvedSource]:
    home = Path.home()
    mounts = {}
    for section, sources in SOURCES.items():
        if section not in ("ssh", tool):
            continue
        options = defaults.get(section, {})
        for key, (relative, kind, is_default) in sources.items():
            if not options.get(key, is_default):
                continue
            resolved = _get_source(home / relative, kind, identity, follow_links=True, history=history)
            if not resolved:
                if key in options:
                    raise ValueError(f"{section}.{key} requires ~/{relative}")
                continue
            mounts[_read_only_mount(resolved.path, relative, kind)] = resolved
        if section != "ssh":
            mounts.update(_skill_mounts(home, tool, options, identity, history))
    return mounts


def _transcript_source(workspace: Path) -> Path:
    cwd = str(workspace)
    # Claude Code 2.1.352 hashes longer keys; only the unshortened ASCII mapping is verified.
    if not cwd.isascii() or not cwd.isprintable() or len(cwd) > 200:
        raise ValueError("claude.sessions requires a printable ASCII workspace path of at most 200 characters")
    if canonical_path(workspace.resolve(strict=True)) != workspace:
        raise ValueError("claude.sessions requires a canonical workspace path")
    return Path.home() / ".claude/projects" / re.sub("[^a-zA-Z0-9]", "-", cwd)


def _capture_transcripts(
    workspace: Path, identity: os.stat_result, mount: BindMount, *, should_create: bool,
) -> os.stat_result:
    home = Path.home()
    cwd = str(workspace)
    source = Path(mount.source)
    _get_source(get_private_root() / "state/workspaces", "transcripts", identity)
    # Punctuation and path separators collapse to the same key, even before APFS case folding.
    name = "transcripts" + source.name.casefold()
    binding = {"workspace": cwd}
    with state_lock(name) as state:
        existing = read_state(state, "workspaces", name)
        if existing is not None and existing != binding:
            raise ValueError("claude.sessions project directory already belongs to another workspace")
        if (_get_source(source, mount.kind, identity) is None) != should_create:
            raise ValueError("claude.sessions project directory changed during capture; retry")
        with ExitStack() as stack:
            directory = stack.enter_context(open_private_directory(home, check_entries=False))
            for part in source.relative_to(home).parts:
                if should_create:
                    with suppress(FileExistsError):
                        os.mkdir(part, 0o700, dir_fd=directory)
                directory = stack.enter_context(open_private_directory(part, directory, check_entries=False))
            info = os.fstat(directory)
            if contains_directory(info, workspace):
                raise ValueError("claude.sessions overlaps the writable workspace")
            try:
                _check_directory(".", info, directory, cwd=cwd)
            except (OSError, ValueError, RecursionError):
                raise ValueError("claude.sessions: unsafe project history or conflicting cwd metadata") from None
        if existing is None:
            write_state(state, "workspaces", name, binding)
    return info


def _recheck_sources(
    mounts: dict[BindMount, ResolvedSource], additional: dict[str, ShareEntry], identity: os.stat_result,
    history: os.stat_result | None, transcripts: Path | None = None,
) -> None:
    for mount, original in mounts.items():
        if mount.kind == "transcripts":
            resolved = _get_source(Path(mount.source), mount.kind, identity)
        elif mount.is_additional:
            _, resolved = resolve_share(additional[mount.destination], identity, history=history)
        else:
            logical = Path.home() / Path(mount.destination).relative_to("/home/sandbox")
            resolved = _get_source(logical, mount.kind, identity, follow_links=True, history=history)
        if (not resolved or resolved.path != original.path or resolved.identity != original.identity
                or (additional and mount.kind != "transcripts" and resolved.hops != original.hops)):
            raise ValueError(f"{mount.destination} changed during capture; retry")
        if transcripts and mount.kind == "directory" and contains_directory(resolved.info, transcripts):
            raise ValueError(f"{mount.destination} overlaps writable project history (claude.sessions)")
        if mount.kind != "file" and get_file_version(resolved.info) != get_file_version(original.info):
            raise ValueError(f"{mount.destination} changed during capture; retry")


def capture_shares(
    defaults: dict, command: list[str], workspace: Path, *, use_config: bool, prepare_history: bool = True,
    tools: tuple[str, ...] = (),
) -> Shares:
    """Use the verified generation's command and the resolved workspace, not a requested image name."""
    if not use_config:
        return Shares()
    entries = validate_share_settings(defaults)
    if not os.environ.get("HOME"):
        raise ValueError("set HOME to an absolute directory to share host files")
    if entries and workspace.resolve(strict=True) != workspace:
        raise ValueError("additional shares require a resolved workspace path")
    identity = workspace.stat()
    tools = tuple(dict.fromkeys((*tools, os.path.basename(command[0]))))
    transcripts = history = history_parent = None
    if "claude" in tools and defaults.get("claude", {}).get("sessions"):
        transcripts = _transcript_source(workspace)
        if existing := _get_source(transcripts, "transcripts", identity):
            history = existing.info
        # Reject a containing share before creating a missing project directory inside it.
        history_parent = next(parent for parent in transcripts.parents if os.path.lexists(parent))
    mounts = {}
    for tool in tools:
        mounts.update(_select_mounts(defaults, tool, identity, history))
    additional = {entry.destination: entry for entry in entries}
    selected = dict(resolve_share(entry, identity, history=history) for entry in entries)
    sources = mounts | selected
    if selected:
        _check_source_conflicts(sources)
    for mount, source in sources.items():
        if mount.kind != "directory":
            continue
        info = source.info
        if contains_directory(info, workspace):
            raise ValueError(f"{mount.destination} overlaps the writable workspace")
        if history_parent and contains_directory(info, history_parent):
            raise ValueError(f"{mount.destination} overlaps writable project history (claude.sessions)")
        try:
            _check_directory(mount.source, info, allow_links=not mount.is_writable)
        except (OSError, ValueError, RecursionError):
            raise ValueError(
                f"cannot verify {mount.destination}; check ownership, permissions, hard links, and special files"
            ) from None
    pending_history = None
    if transcripts:
        mount = BindMount(str(transcripts), "/home/sandbox/.claude/projects/-workspace", "transcripts")
        if history or prepare_history:
            if selected:
                _recheck_sources(sources, additional, identity, history)
            history = _capture_transcripts(workspace, identity, mount, should_create=history is None)
            mounts[mount] = ResolvedSource(transcripts, history, ())
        else:
            pending_history = mount
    mounts.update(selected)
    agent = _capture_agent(identity) if defaults.get("ssh", {}).get("forward_agent") else None
    _recheck_sources(mounts, additional, identity, history, transcripts)
    return Shares(
        tuple(mounts), tuple(source.identity for source in mounts.values()), agent,
        additional_sources=tuple(entry.source for entry in entries),
        additional_hops=tuple(source.hops for source in selected.values()),
        builtin_hops=tuple(source.hops for mount, source in mounts.items() if not mount.is_additional),
        pending_history=pending_history,
    )


def require_shares(
    defaults: dict, generation: dict, workspace: Path, *, use_config: bool, prepare_history: bool = True,
    tools: tuple[str, ...] = (),
) -> Shares:
    try:
        command = generation["identity"]["command"]
        shares = capture_shares(defaults, command, workspace, use_config=use_config, prepare_history=prepare_history,
                                tools=tools)
        if shares.additional_sources:
            environment = [f"{key}={value}" for key, value in defaults.get("env", {}).items()]
            validate_share_runtime(shares.mounts, command, environment)
        return shares
    except (OSError, ValueError) as error:
        raise SystemExit(f"sbx: cannot verify host shares: {error}") from None
