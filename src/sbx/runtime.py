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
class Instance:
    name: str
    token: str
    workspace: Path
    generation: dict | None
    project: str | None = None

    def inspect(self, container: Path, *, for_launch: bool = False) -> str | None:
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
            os.write(2, f"sbx: cannot confirm cleanup of {instance.name}: {error}\n".encode())
        return False
    return True
