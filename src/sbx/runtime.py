from contextlib import suppress
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import subprocess

from .build import check_status, is_image_path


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


@dataclass(frozen=True)
class ContainerIdentity:
    name: str
    token: str

    def inspect(self, container: Path, *, project: str | None = None) -> str | None:
        result = subprocess.run([container, "inspect", self.name], stdin=subprocess.DEVNULL, capture_output=True)
        missing = f"Error: container not found: {self.name}\n".encode()
        if result.returncode == 1 and not result.stdout and result.stderr == missing:
            return None
        if result.returncode < 0:
            check_status(result.returncode)
        if result.returncode:
            raise SystemExit(f"sbx: cannot inspect {self.name}: {result.stderr.decode(errors='replace').strip()}")
        try:
            instance, = json.loads(result.stdout, object_pairs_hook=require_unique_keys)
            state = instance["status"]["state"]
            if state not in ("running", "stopped") or not self.matches(instance, project):
                raise ValueError
            return state
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise SystemExit(f"sbx: cannot verify container {self.name}") from None

    def matches(self, instance: dict, project: str | None) -> bool:
        config = instance["configuration"]
        labels = {"sbx.instance": self.token}
        if project is not None:
            labels["sbx.project"] = project
        return instance["id"] == config["id"] == self.name and config["labels"] == labels


@dataclass(frozen=True)
class Instance(ContainerIdentity):
    workspace: Path
    generation: dict

    def create(self, container: Path) -> None:
        result = subprocess.run([
            container, "create", "--rm", "-it", "--init", "--name", self.name,
            "--label", f"sbx.instance={self.token}", "--platform", "linux/arm64", "--user", "sandbox",
            "--mount", "type=bind,source=.,target=/workspace", "--workdir", "/workspace",
            self.generation["stage"], *self.generation["identity"]["command"],
        ], cwd=self.workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        check_status(result.returncode)
        if self.inspect(container) != "stopped":
            raise SystemExit(f"sbx: expected a stopped container {self.name}")

    def matches(self, instance: dict, project: str | None) -> bool:
        config = instance["configuration"]
        image = config["image"]
        process = config["initProcess"]
        platform = config["platform"]
        stage = self.generation["stage"]
        identity = self.generation["identity"]
        entries = process["environment"]
        if not isinstance(entries, list):
            return False
        environment = dict(item.split("=", 1) for item in entries)
        command = identity["command"] if project is None else ["/usr/bin/sleep", "infinity"]
        return (
            super().matches(instance, project)
            and image["reference"] in (stage, f"docker.io/{stage}")
            and image["descriptor"]["digest"] == identity["index"]
            and platform["os"] == "linux" and platform["architecture"] == "arm64"
            and config["useInit"] is True and process["terminal"] is (project is None)
            and process["user"] == {"raw": {"userString": "sandbox"}}
            and len(environment) == len(entries) and environment["HOME"] == "/home/sandbox"
            and all(is_image_path(directory) for directory in environment["PATH"].split(":"))
            and process["executable"] == command[0] and process["arguments"] == command[1:]
            and process["workingDirectory"] == "/workspace" and config["readOnly"] is False
            and config["mounts"] == [{
                "type": {"virtiofs": {}}, "source": str(self.workspace), "destination": "/workspace", "options": [],
            }]
            and config["ssh"] is False and config["publishedSockets"] == [] and config["publishedPorts"] == []
        )


def cleanup_disposable(container: Path, instance: ContainerIdentity) -> None:
    try:
        if instance.inspect(container) is None:
            return
        result = subprocess.run(
            [container, "delete", "--force", instance.name], stdin=subprocess.DEVNULL, capture_output=True,
        )
        # --rm can finish between inspect and delete on a normal nonzero guest exit.
        if result.returncode and instance.inspect(container) is not None:
            raise OSError(result.stderr.decode(errors="replace").strip() or "delete failed")
    except (OSError, SystemExit) as error:
        with suppress(OSError):
            os.write(2, f"sbx: cannot confirm cleanup of {instance.name}: {error}\n".encode())
