from contextlib import suppress
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess

from ..diagnostics import DiagnosticError, format_diagnostic
from ..settings import is_image_path
from .process import check_status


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


def _inspect_container(container: Path, name: str) -> subprocess.CompletedProcess | None:
    result = subprocess.run([container, "inspect", name], stdin=subprocess.DEVNULL, capture_output=True)
    missing = f"Error: container not found: {name}\n".encode()
    if result.returncode == 1 and not result.stdout and result.stderr == missing:
        return None
    return result


def run_transition(container: Path, action: str, name: str) -> None:
    result = subprocess.run([container, action, name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    check_status(result.returncode)
    if action == "delete" and _inspect_container(container, name) is not None:
        raise SystemExit(f"sbx: cannot confirm deletion of {name}")


@dataclass(frozen=True)
class Instance:
    name: str
    token: str
    workspace: Path
    generation: dict | None
    project: str | None = None

    def inspect(self, container: Path, *, for_launch: bool = False) -> str | None:
        result = _inspect_container(container, self.name)
        if result is None:
            return None
        if result.returncode < 0:
            check_status(result.returncode)
        if result.returncode:
            raise SystemExit(f"sbx: cannot inspect {self.name}: {result.stderr.decode(errors='replace').strip()}")
        try:
            instance, = json.loads(result.stdout, object_pairs_hook=require_unique_keys)
            state = instance["status"]["state"]
            if state not in ("running", "stopped") or not self.matches(instance):
                raise ValueError
            config = instance["configuration"]
            if for_launch and not (
                config.get("networks") == instance["status"].get("networks") == []
                and config.get("capAdd") == ["CAP_NET_ADMIN"] and config.get("capDrop") == []
                and config.get("dns") == {"nameservers": ["192.168.127.1"], "options": [], "searchDomains": []}
            ):
                raise SystemExit(f"sbx: incompatible network on {self.name}; cannot launch")
            return state
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise SystemExit(f"sbx: cannot verify container {self.name}") from None

    @property
    def user(self) -> str:
        return "0:0" if self.generation is None else "sandbox"

    def check_conflicts(self, container: Path) -> None:
        listing = subprocess.run([container, "list", "--all", "--format", "json"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        check_status(listing.returncode)
        try:
            rows = json.loads(listing.stdout)
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                if row["id"] == self.name or row["configuration"]["labels"].get("sbx.project") == self.project:
                    raise SystemExit(f"sbx: conflicting container {row['id']}; cannot create sandbox")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise SystemExit("sbx: cannot verify container inventory") from None

    def create(self, container: Path) -> None:
        stage = "ubuntu:24.04" if self.generation is None else self.generation["stage"]
        selection = ["--user", self.user] if self.project is None else ["--label", f"sbx.project={self.project}"]
        # Resolve `.` in the child so path characters never enter --mount's grammar.
        result = subprocess.run([
            container, "create", "--init", "--name", self.name,
            "--label", f"sbx.instance={self.token}", *selection, "--platform", "linux/arm64",
            "--network", "none", "--dns", "192.168.127.1", "--cap-add", "NET_ADMIN",
            "--mount", "type=bind,source=.,target=/workspace", "--workdir", "/workspace",
            "--entrypoint", "/usr/bin/sleep", stage, "infinity",
        ], cwd=self.workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        check_status(result.returncode)
        if self.inspect(container, for_launch=True) != "stopped":
            raise SystemExit(f"sbx: expected a stopped container {self.name}")

    def matches(self, instance: dict) -> bool:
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
        return (
            instance["id"] == config["id"] == self.name and config["labels"] == labels
            and platform["os"] == "linux" and platform["architecture"] == "arm64"
            and config["useInit"] is True and process["terminal"] is False
            and process["user"] == {"raw": {"userString": self.user}}
            and len(environment) == len(entries) and (self.generation is None or environment["HOME"] == "/home/sandbox")
            and all(is_image_path(directory) for directory in environment["PATH"].split(":"))
            and process["executable"] == "/usr/bin/sleep" and process["arguments"] == ["infinity"]
            and process["workingDirectory"] == "/workspace" and config["readOnly"] is False
            and config["mounts"] == [{
                "type": {"virtiofs": {}}, "source": str(self.workspace), "destination": "/workspace", "options": [],
            }]
            and config["ssh"] is False and config["publishedSockets"] == [] and config["publishedPorts"] == []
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
        with suppress(OSError):
            message = format_diagnostic(f"sbx: cannot confirm cleanup of {instance.name}: {error}", is_warning=True)
            os.write(2, (message + "\n").encode())
        return False
    return True
