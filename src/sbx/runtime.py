from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess

from .build import check_status, is_image_path


@dataclass(frozen=True)
class Instance:
    name: str
    token: str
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

    def inspect(self, container: Path) -> str | None:
        result = subprocess.run([container, "inspect", self.name], stdin=subprocess.DEVNULL, capture_output=True)
        missing = f"Error: container not found: {self.name}\n".encode()
        if result.returncode == 1 and not result.stdout and result.stderr == missing:
            return None
        if result.returncode < 0:
            check_status(result.returncode)
        if result.returncode:
            raise SystemExit(f"sbx: cannot inspect {self.name}: {result.stderr.decode(errors='replace').strip()}")
        try:
            instance, = json.loads(result.stdout)
            state = instance["status"]["state"]
            if state not in ("running", "stopped") or not self.matches(instance):
                raise ValueError
            return state
        except (KeyError, TypeError, ValueError, AttributeError):
            raise SystemExit(f"sbx: cannot verify container {self.name}") from None

    def matches(self, instance: dict) -> bool:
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
        return (
            instance["id"] == config["id"] == self.name and config["labels"] == {"sbx.instance": self.token}
            and image["reference"] in (stage, f"docker.io/{stage}")
            and image["descriptor"]["digest"] == identity["index"]
            and platform["os"] == "linux" and platform["architecture"] == "arm64"
            and config["useInit"] is True and process["terminal"] is True
            and process["user"] == {"raw": {"userString": "sandbox"}}
            and len(environment) == len(entries) and environment["HOME"] == "/home/sandbox"
            and all(is_image_path(directory) for directory in environment["PATH"].split(":"))
            and process["executable"] == identity["command"][0] and process["arguments"] == identity["command"][1:]
            and process["workingDirectory"] == "/workspace" and config["readOnly"] is False
            and config["mounts"] == [{
                "type": {"virtiofs": {}}, "source": str(self.workspace), "destination": "/workspace", "options": [],
            }]
            and config["ssh"] is False and config["publishedSockets"] == [] and config["publishedPorts"] == []
        )


def cleanup_disposable(container: Path, instance: Instance) -> None:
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
