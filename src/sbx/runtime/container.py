from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Literal

from ..diagnostics import DiagnosticError, write_diagnostic
from ..settings import is_image_path
from .process import check_status


WORKSPACE_SETTINGS = "/workspace/.sbx"


def container_executable() -> Path:
    executable = shutil.which("container")
    if not executable:
        releases = "https://github.com/apple/container/releases"
        raise DiagnosticError(
            f"install Apple Container: {releases}",
            terminal=f"container not found on PATH. Install Apple Container: {releases}",
        )
    return Path(executable).absolute()


def prepare_runtime(container: Path) -> None:
    status = subprocess.run(
        [container, "system", "status", "--format", "json"], stdout=subprocess.PIPE
    )
    try:
        info = json.loads(status.stdout)
    except ValueError:
        raise SystemExit("sbx: cannot read `container system status --format json`") from None

    match status.returncode, info:
        case 1, {"status": "unregistered" | "not running"}:
            command = ["start", "--enable-kernel-install"]
        case 0, {"status": "running", "paths": {"appRoot": str(root)}} if root.startswith("/"):
            # Container 1.8 has no kernel query; KernelService checks this default symlink.
            if (Path(root) / "kernels/default.kernel-arm64").exists():
                return
            command = ["kernel", "set", "--recommended"]
        case _:
            raise SystemExit("sbx: unexpected `container system status`; check Apple Container version")

    result = subprocess.run([container, "system", *command])
    if result.returncode:
        raise SystemExit(result.returncode)


def canonical_path(workspace: Path) -> Path:
    # Path.resolve preserves alias spelling on case-insensitive APFS volumes,
    # but Container resolves source=. using the physical child cwd.
    if not hasattr(fcntl, "F_GETPATH"):
        return workspace
    fd = os.open(workspace, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return Path(os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")))
    finally:
        os.close(fd)


def require_unique_keys(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _inspect_container(container: Path, name: str, *, timeout: int | None = None) -> subprocess.CompletedProcess | None:
    result = subprocess.run([container, "inspect", name], stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    missing = f"Error: container not found: {name}\n".encode()
    if result.returncode == 1 and not result.stdout and result.stderr == missing:
        return None
    return result


def start_disposable(container: Path, name: str, *, agent_socket: str | None = None) -> None:
    # Container 1.8 selects the forwarded socket from start's environment, not create or exec.
    env = {**os.environ, "SSH_AUTH_SOCK": agent_socket} if agent_socket else None
    result = subprocess.run([container, "start", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, env=env)
    check_status(result.returncode)


def _validate_bind_path(path: str) -> None:
    # Validate recorded paths without requiring the host source to still exist.
    if (not isinstance(path, str) or not path.startswith("/") or not path.isprintable()
            or path != path.rstrip() or any(char in path for char in ":,=")
            or any(part in ("", ".", "..") for part in path[1:].split("/"))):
        raise ValueError("invalid bind mount path")


RESERVED_HOME_PATHS = tuple(Path(path) for path in (
    ".sbx", ".ssh", ".agents/skills", ".claude/skills", ".claude/CLAUDE.md", ".claude/rules", ".claude/agents",
    ".claude/settings.json", ".claude/settings.local.json", ".claude/projects", ".claude/.credentials.json",
    ".claude.json", ".codex/AGENTS.md", ".codex/auth.json", ".codex/sessions", ".codex/history.jsonl",
    ".gitconfig", ".git-credentials", ".config/git", ".gnupg", ".aws", ".netrc", ".npmrc", ".docker/config.json",
    ".kube/config", ".config/gh", ".config/gcloud", ".profile", ".bashrc", ".bash_profile", ".bash_login",
    ".bash_logout", ".config/environment.d", "bin", ".local/bin", ".local/lib", ".cargo/bin",
))


def _overlaps(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def validate_share_destination(destination: str) -> None:
    _validate_bind_path(destination)
    if any(char in destination for char in "\\$*?[]"):
        raise ValueError("expected a literal share destination")
    if destination in ("/datasets", "/references") or destination.startswith("/mnt/"):
        return
    if not destination.startswith("/home/sandbox/"):
        raise ValueError("expected a share destination under /home/sandbox or /mnt, or at /datasets or /references")
    relative = Path(destination).relative_to("/home/sandbox")
    if any(_overlaps(relative, reserved) for reserved in RESERVED_HOME_PATHS):
        raise ValueError("share destination overlaps a protected sandbox path")


@dataclass(frozen=True)
class BindMount:
    source: str
    destination: str
    kind: Literal["file", "directory", "transcripts"]
    # None identifies built-in grants whose access is fixed by kind.
    writable: bool | None = None

    def __post_init__(self) -> None:
        _validate_bind_path(self.source)
        if self.is_additional:
            if not isinstance(self.writable, bool) or self.kind not in ("file", "directory"):
                raise ValueError("expected a file or directory with boolean writable access")
            validate_share_destination(self.destination)
            return
        _validate_bind_path(self.destination)
        home = "/home/sandbox/"
        if not self.destination.startswith(home) or self.destination.removeprefix(home) in (
            ".ssh", ".codex", ".claude", ".agents", ".claude/skills", ".agents/skills", ".claude/projects",
        ):
            raise ValueError("expected a selected bind mount inside the sandbox home")
        if self.kind == "transcripts":
            if self.destination != "/home/sandbox/.claude/projects/-workspace":
                raise ValueError("invalid writable transcript destination")
        elif self.kind not in ("file", "directory"):
            raise ValueError("unknown bind mount kind")

    @property
    def is_additional(self) -> bool:
        return self.writable is not None

    @property
    def is_writable(self) -> bool:
        return self.kind == "transcripts" or self.writable is True

    def configuration(self) -> dict:
        return {
            "type": {"virtiofs": {}}, "source": self.source, "destination": self.destination,
            "options": [] if self.is_writable else ["ro"],
        }


def validate_share_runtime(mounts: tuple[BindMount, ...], command: list[str], environment: list[str]) -> None:
    paths = [Path(command[0])]
    for entry in environment:
        key, _, value = entry.partition("=")
        if key == "LD_PRELOAD":
            value = value.replace(" ", ":")
        elif key == "LD_LIBRARY_PATH":
            value = value.replace(";", ":")
        elif key not in ("PATH", "PYTHONPATH", "NODE_PATH"):
            continue
        # Linux resolves relative entries from the guest workdir and treats // like /.
        for path in value.split(":"):
            absolute = "/" + path.lstrip("/") if path.startswith("/") else "/workspace/" + path
            paths.append(Path(os.path.normpath(absolute)))
    for mount in mounts:
        if mount.is_additional and any(_overlaps(Path(mount.destination), path) for path in paths):
            raise ValueError("share destination overlaps the image command or a runtime search path")


def active_peers(container: Path, name: str, project: str | None, *, creating: bool) -> list[dict]:
    try:
        listing = subprocess.run(
            [container, "list", "--all", "--format", "json"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit("sbx: container inventory timed out") from None
    if listing.returncode > 0:
        raise SystemExit("sbx: cannot verify container inventory")
    check_status(listing.returncode)
    try:
        rows = json.loads(listing.stdout, object_pairs_hook=require_unique_keys)
        if not isinstance(rows, list):
            raise ValueError
        peers = []
        for row in rows:
            labels = row["configuration"]["labels"]
            if creating and (row["id"] == name or (
                project is not None and labels.get("sbx.project") == project
            )):
                raise SystemExit(f"sbx: conflicting container {row['id']}; cannot create sandbox")
            if "sbx.instance" in labels and row["id"] != name and row["status"]["state"] != "stopped":
                peers.append(row["configuration"])
        return peers
    except (AttributeError, KeyError, TypeError, ValueError):
        raise SystemExit("sbx: cannot verify container inventory") from None


# Container 1.8 creates a new root-only socket on each start, not on each exec.
PREPARE_SSH_AGENT = """
set -eu
socket=/var/host-services/ssh-auth.sock
[ "$SSH_AUTH_SOCK" = "$socket" ]
[ "$(/usr/bin/id -u)" = 0 ]
uid=$(/usr/bin/id -u sandbox)
gid=$(/usr/bin/id -g sandbox)
[ "$uid" -gt 0 ]
[ "$gid" -gt 0 ]
check_socket() {
    [ -S "$socket" ]
    [ ! -L "$socket" ]
    [ "$(/usr/bin/readlink -e -- "$socket")" = "$socket" ]
    [ "$(/usr/bin/stat -c '%a:%u:%g' -- "$socket")" = "600:$1" ]
}
check_socket 0:0
/usr/bin/chown -h -- "$uid:$gid" "$socket"
check_socket "$uid:$gid"
/usr/bin/setpriv --reuid="$uid" --regid="$gid" --clear-groups -- /usr/bin/test -w "$socket"
"""


@dataclass(frozen=True)
class Instance:
    name: str
    token: str
    workspace: Path
    generation: dict | None
    project: str | None = None
    mounts: tuple[BindMount, ...] = ()
    forward_agent: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.mounts, tuple) or not all(isinstance(mount, BindMount) for mount in self.mounts):
            raise ValueError("expected a tuple of bind mounts")
        if not isinstance(self.forward_agent, bool):
            raise ValueError("expected a boolean for SSH agent forwarding")
        if (self.mounts or self.forward_agent) and self.generation is None:
            raise ValueError("host shares require a managed image")
        destinations = {Path(mount.destination) for mount in self.mounts}
        if len(destinations) != len(self.mounts) or any(destinations.intersection(p.parents) for p in destinations):
            raise ValueError("overlapping bind mount destinations")

    def inspect(self, container: Path, *, for_launch: bool = False, data_disk: Path | None = None) -> str | None:
        instance = self.inspect_details(container, for_launch=for_launch, data_disk=data_disk)
        return instance["status"]["state"] if instance else None

    def inspect_details(self, container: Path, *, for_launch: bool, data_disk: Path | None) -> dict | None:
        result = _inspect_container(container, self.name, timeout=30 if data_disk else None)
        if result is None:
            return None
        if result.returncode < 0:
            check_status(result.returncode)
        if result.returncode:
            raise SystemExit(f"sbx: cannot inspect {self.name}: {result.stderr.decode(errors='replace').strip()}")
        try:
            instance, = json.loads(result.stdout, object_pairs_hook=require_unique_keys)
        except (TypeError, ValueError, RecursionError):
            raise SystemExit(f"sbx: cannot verify container {self.name}") from None
        return self.validate_details(instance, for_launch=for_launch, data_disk=data_disk)

    def validate_details(self, instance: dict, *, for_launch: bool, data_disk: Path | None) -> dict:
        try:
            state = instance["status"]["state"]
            if state not in ("running", "stopped") or not self.matches(instance, data_disk=data_disk):
                raise ValueError
            config = instance["configuration"]
            if for_launch and any(mount.is_additional for mount in self.mounts):
                command = self.generation["identity"]["command"]
                try:
                    validate_share_runtime(self.mounts, command, config["initProcess"]["environment"])
                except ValueError as error:
                    raise SystemExit(f"sbx: {error} on {self.name}") from None
            if for_launch and not (
                config.get("networks") == instance["status"].get("networks") == []
                and config.get("capAdd") == ["CAP_NET_ADMIN"] and config.get("capDrop") == []
                and config.get("dns") == {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []}
            ):
                raise SystemExit(f"sbx: incompatible network on {self.name}; cannot launch")
            paths = config.get("readonlyPaths")
            if for_launch and not (
                isinstance(paths, list) and all(isinstance(path, str) for path in paths)
                and [path for path in paths if path == "/workspace" or path.startswith("/workspace/")]
                == [WORKSPACE_SETTINGS]
            ):
                advice = "Check your Apple Container version."
                if self.project is not None:
                    advice = "Check the ID in sbx ls and back up guest files before replacing the disk."
                raise SystemExit(f"sbx: incompatible read-only paths on {self.name}; "
                                 f"expected {WORKSPACE_SETTINGS}. {advice}")
            return instance
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise SystemExit(f"sbx: cannot verify container {self.name}") from None

    @property
    def user(self) -> str:
        return "0:0" if self.generation is None else "sandbox"

    def active_peers(self, container: Path, *, creating: bool) -> list[dict]:
        return active_peers(container, self.name, self.project, creating=creating)

    def create(self, container: Path) -> None:
        stage = "ubuntu:24.04" if self.generation is None else self.generation["stage"]
        if self.project is not None:
            raise ValueError("a persistent VM requires an independent disk")
        shares = ["--ssh"] if self.forward_agent else []
        for mount in self.mounts:
            if mount.kind == "file":
                mode = "" if mount.is_writable else ":ro"
                shares.extend(["--volume", f"{mount.source}:{mount.destination}{mode}"])
            else:
                mode = "" if mount.is_writable else ",readonly"
                shares.extend(["--mount", f"type=bind,source={mount.source},target={mount.destination}{mode}"])
        # Resolve `.` in the child so path characters never enter --mount's grammar.
        result = subprocess.run([
            container, "create", "--init", "--name", self.name,
            "--label", f"sbx.instance={self.token}", "--user", self.user, "--platform", "linux/arm64",
            "--network", "none", "--dns", "192.168.127.1", "--cap-add", "NET_ADMIN",
            "--mount", "type=bind,source=.,target=/workspace", "--read-only-path", WORKSPACE_SETTINGS,
            *shares, "--workdir", "/workspace",
            "--entrypoint", "/usr/bin/sleep", stage, "infinity",
        ], cwd=self.workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        check_status(result.returncode)
        if self.inspect(container, for_launch=True) != "stopped":
            raise SystemExit(f"sbx: expected a stopped container {self.name}")

    def prepare_ssh_agent(self, container: Path) -> None:
        if not self.forward_agent:
            return
        if self.inspect(container, for_launch=True) != "running":
            raise SystemExit(f"sbx: expected a running container {self.name}")
        result = subprocess.run([
            container, "exec", "--workdir", "/", "--user", "0:0", self.name,
            "/bin/bash", "--noprofile", "--norc", "-p", "-c", PREPARE_SSH_AGENT,
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        if result.returncode:
            raise SystemExit(f"sbx: cannot prepare forwarded SSH agent on {self.name}")

    def matches(self, instance: dict, *, data_disk: Path | None = None) -> bool:
        config = instance["configuration"]
        labels = {"sbx.instance": self.token}
        if self.project is not None:
            labels["sbx.project"] = self.project
        image = config["image"]
        process = config["initProcess"]
        platform = config["platform"]
        if self.generation is None:
            if image["reference"] not in ("ubuntu:24.04", "docker.io/library/ubuntu:24.04"):
                return False
        else:
            stage = self.generation["stage"]
            if (image["reference"] not in (stage, f"docker.io/{stage}")
                    or image["descriptor"]["digest"] != self.generation["identity"]["index"]):
                return False
        entries = process["environment"]
        if not isinstance(entries, list):
            return False
        environment = dict(item.split("=", 1) for item in entries)
        blocks = []
        if data_disk is not None:
            if (entries != ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
                    or platform.get("variant") != "v8" or config.get("stopSignal") is not None):
                return False
            block = {"format": "ext4", "cache": {"on": {}}, "sync": {"fsync": {}}}
            blocks.append({"type": {"block": block}, "source": str(data_disk),
                           "destination": "/run/sbx-data", "options": []})
        return (
            instance["id"] == config["id"] == self.name and config["labels"] == labels
            and platform["os"] == "linux" and platform["architecture"] == "arm64"
            and config["useInit"] is True and process["terminal"] is False
            and process["user"] == {"raw": {"userString": self.user}}
            and len(environment) == len(entries) and (self.generation is None or environment["HOME"] == "/home/sandbox")
            and all(is_image_path(directory) for directory in environment["PATH"].split(":"))
            and process["executable"] == "/usr/bin/sleep" and process["arguments"] == ["infinity"]
            and process["workingDirectory"] == "/workspace" and config["readOnly"] is False
            # Container 1.8 reports all --volume entries before --mount, regardless of flag order.
            and config["mounts"] == [
                *(mount.configuration() for mount in self.mounts if mount.kind == "file"),
                {"type": {"virtiofs": {}}, "source": str(self.workspace), "destination": "/workspace", "options": []},
                *(mount.configuration() for mount in self.mounts if mount.kind != "file"),
                *blocks,
            ]
            and config["ssh"] is self.forward_agent and config["publishedSockets"] == [] and config["publishedPorts"] == []
        )


def cleanup_disposable(container: Path, instance: Instance) -> bool:
    try:
        if instance.inspect(container) is None:
            return True
        result = subprocess.run(
            [container, "delete", "--force", instance.name], stdin=subprocess.DEVNULL, capture_output=True,
        )
        if result.returncode and instance.inspect(container) is not None:
            raise OSError(result.stderr.decode(errors="replace").strip() or "delete failed")
    except (OSError, SystemExit) as error:
        # The removal progress row is still live until this check returns.
        write_diagnostic(f"sbx: cannot confirm cleanup of {instance.name}: {error}",
                         is_warning=True, start_new_line=True)
        return False
    return True
