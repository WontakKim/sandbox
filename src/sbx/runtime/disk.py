from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryFile
from typing import BinaryIO

from ..state import get_private_root
from .container import Instance, require_unique_keys


@dataclass(frozen=True)
class Disk:
    """Callers hold the state and disk locks. A failed operation does not imply that nothing changed."""

    sandbox: str
    device: int
    inode: int

    @property
    def identity(self) -> dict[str, int]:
        return {"device": self.device, "inode": self.inode}

    def verify_file(self) -> None:
        _validate_sandbox(self.sandbox)
        try:
            info = (get_private_root() / "state" / f"{self.sandbox}.ext4").lstat()
            if (type(self.device) is not int or type(self.inode) is not int
                    or self.device != info.st_dev or self.inode != info.st_ino
                    or info.st_uid != os.geteuid() or info.st_mode != stat.S_IFREG | 0o600 or info.st_nlink != 1):
                raise ValueError
        except (OSError, ValueError):
            raise SystemExit("sbx: cannot verify the private sandbox disk") from None

    def _request(self, action: str, **fields) -> dict:
        self.verify_file()
        result = _invoke(action, self.sandbox, disk=self.identity, **fields)
        self.verify_file()
        return result

    @contextmanager
    def export(self, targets: list[str]) -> Iterator[BinaryIO]:
        """Yield untrusted tar data. The native reader checks for entries that tar omits at each target."""
        with TemporaryFile(dir=get_private_root() / "state") as output:
            self._request("export", output=output, targets=targets)
            output.seek(0)
            yield output

    def create(self, container: Path, instance: Instance) -> None:
        reply = self._request("create", **_owner(instance), **_launch(instance))
        if reply != {"state": "stopped"} or self.inspect(container, instance, for_launch=True) != "stopped":
            raise SystemExit("sbx: cannot confirm creation of a stopped sandbox VM")

    def inspect(self, container: Path, instance: Instance, *, for_launch: bool = False) -> str | None:
        reply = self._request("verify", **_owner(instance))
        try:
            state = instance.inspect(container, for_launch=for_launch)
        except (OSError, SystemExit) as error:
            if isinstance(error, SystemExit) and isinstance(error.code, int):
                raise
            raise SystemExit("sbx: cannot verify container; check Apple Container and sandbox settings") from None
        if reply != {"state": state or "absent"}:
            raise SystemExit("sbx: cannot confirm the sandbox VM and disk attachment")
        self.verify_file()
        return state

    def require_detached(self) -> None:
        if self._request("detached") != {"state": "absent"}:
            raise SystemExit("sbx: cannot confirm release of the sandbox disk")


def _launch(instance: Instance) -> dict:
    mounts = [{"source": mount.source, "destination": mount.destination, "kind": mount.kind,
               "writable": mount.is_writable} for mount in instance.mounts]
    return {"workspace": str(instance.workspace), "mounts": mounts, "ssh": instance.forward_agent}


def _owner(instance: Instance) -> dict:
    if (not isinstance(instance.name, str)
            or not re.fullmatch(r"sbx-r-[0-9a-f]{32}", instance.name)
            or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                       for value in (instance.token, instance.project))):
        raise SystemExit("sbx: invalid sandbox VM identity")
    run = {"id": instance.name, "token": instance.token, "project": instance.project}
    return {"generation": instance.generation, "run": run}


def _validate_sandbox(sandbox: str) -> None:
    if not isinstance(sandbox, str) or not re.fullmatch(r"sbx-p-[0-9a-f]{32}", sandbox):
        raise SystemExit("sbx: invalid sandbox disk ID")


class ProvisionRejected(SystemExit):
    """No helper is in flight. The caller still has to check whether it left a disk."""


def runtime_executable(*, provisioning: bool = False) -> Path:
    runtime = shutil.which("sbx-runtime")
    if not runtime:
        error = ProvisionRejected if provisioning else SystemExit
        raise error("sbx: install sbx-runtime on PATH to use persistent disks")
    return Path(runtime).absolute()


def is_generation(generation: dict) -> bool:
    return (isinstance(generation, dict) and generation.keys() == {"stage", "identity"}
            and isinstance(generation["identity"], dict)
            and generation["identity"].keys() == {"index", "manifest", "layers", "command"})


def _invoke(action: str, sandbox: str, *, output: BinaryIO | None = None, **fields) -> dict:
    if "generation" in fields and not is_generation(fields["generation"]):
        raise SystemExit("sbx: invalid sandbox image generation")
    provisioning = action in ("provision", "workspace-provision")
    runtime = runtime_executable(provisioning=provisioning)
    try:
        result = subprocess.run(
            [runtime, action], input=json.dumps({"sandbox": sandbox, **fields}).encode(),
            env={"HOME": str(Path.home())}, stdout=output or subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=160 if action.startswith("workspace-") else None,
        )
    except subprocess.TimeoutExpired:
        raise SystemExit(f"sbx: sbx-runtime {action} timed out; action not confirmed") from None
    except OSError:
        raise SystemExit("sbx: cannot run sbx-runtime; check the installation") from None
    if result.returncode:
        if action == "export":
            raise SystemExit("sbx: cannot verify the stopped disk; check for occupied share targets, "
                             "available disk space and Apple Container 1.8.0")
        error = ProvisionRejected if provisioning and result.returncode > 0 else SystemExit
        raise error(f"sbx: cannot confirm sbx-runtime {action}; check Apple Container 1.8.0 and disk access")
    if output is not None:
        return {}
    try:
        reply = json.loads(result.stdout, object_pairs_hook=require_unique_keys)
        if not isinstance(reply, dict):
            raise ValueError
        return reply
    except (ValueError, RecursionError):
        raise SystemExit(f"sbx: invalid sbx-runtime {action} response") from None


def provision(sandbox: str, generation: dict) -> Disk:
    return _provision("provision", sandbox, generation)


def _provision(action: str, sandbox: str, generation: dict) -> Disk:
    _validate_sandbox(sandbox)
    result = _invoke(action, sandbox, generation=generation)
    try:
        disk = Disk(sandbox, **result)
    except TypeError:
        raise SystemExit("sbx: invalid sbx-runtime provision response") from None
    disk.verify_file()
    return disk
