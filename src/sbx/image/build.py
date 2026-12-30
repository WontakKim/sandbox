import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from ..diagnostics import DiagnosticError
from ..host_cas import HostCAs
from ..progress import Progress
from ..runtime.process import check_status
from ..settings import BUILTIN_AGENTS, BUILTIN_IMAGES
from ..state import read_state, write_state
from .definitions import Definition, load_builtin
from .generations import (
    begin_publication, current_image, image_identity, inspect_image, record_consumer, record_current,
    verify_build_output,
)


def build_stage(
    container: Path, state: int, stage: str, context: str, parent: tuple[str, dict] | None = None,
    *, download_ca: bytes | None = None,
) -> None:
    """Use one private cache under the images lock, never Apple's shared builder."""
    builder = shutil.which("sbx-builder")
    network = shutil.which("sbx-network")
    if not builder or not network:
        missing = "sbx-builder" if not builder else "sbx-network"
        raise DiagnosticError(
            "install sbx-builder and sbx-network on PATH before building",
            terminal=f"{missing} not found on PATH. Check the sbx helper installation.",
        )
    owner = read_state(state, "builder")
    if owner is None:
        owner = {"id": f"sbx-b-{uuid4().hex}", "token": uuid4().hex, "created": int(time.time())}
        write_state(state, "builder", owner)
    elif not (
        set(owner) == {"id", "token", "created"}
        and isinstance(owner["id"], str) and re.fullmatch(r"sbx-b-[a-f0-9]{32}", owner["id"])
        and isinstance(owner["token"], str) and re.fullmatch(r"[a-f0-9]{32}", owner["token"])
        and type(owner["created"]) is int and owner["created"] > 0
    ):
        raise SystemExit("sbx: invalid builder ownership record")
    command = [
        Path(builder).absolute(), "build", container, Path(network).absolute(),
        owner["id"], owner["token"], str(owner["created"]), "--tag", stage, context,
    ]
    env = {key: os.environ[key] for key in ("HOME", "CFFIXED_USER_HOME", "TMPDIR") if key in os.environ}
    if parent:
        name, generation = parent
        record_consumer(state, name, generation, stage)
    stdin = subprocess.DEVNULL if download_ca is None else None
    result = subprocess.run(command, env=env, input=download_ca, stdin=stdin)
    if parent and result.returncode >= 0:
        record_current(state, name, generation)
    check_status(result.returncode)


def build_image(
    container: Path, state: int, name: str, definition: Definition, progress: Progress,
    *, download_host_cas: HostCAs | None = None,
) -> dict:
    progress.step(f"[internal] check {name}")
    latest = f"sbx/{name}:latest"
    previous = current_image(container, state, name)
    parent = None
    if definition.parent:
        progress.step(f"[internal] resolve parent {definition.parent}")
        parent = current_image(container, state, definition.parent)
        if parent is not None:
            progress.reused()
        else:
            if definition.parent not in BUILTIN_IMAGES:
                raise SystemExit(f"sbx: missing parent; run `sbx build {definition.parent} --no-config` first")
            parent = build_image(
                container, state, definition.parent, load_builtin(definition.parent), progress,
                download_host_cas=download_host_cas,
            )
    progress.step(f"[image] build {name}")
    stage = f"sbx/{name}:{uuid4().hex}"
    if inspect_image(container, stage) is not None:
        raise SystemExit(f"sbx: staging image already exists: {stage}")
    with TemporaryDirectory() as context:
        path = Path(context) / "Containerfile"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(definition.recipe)
        for source, data in definition.files:
            target = Path(context) / source
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as file:
                file.write(data)
                # COPY installs root-owned files. The context itself remains private (0700).
                os.fchmod(file.fileno(), 0o644)
        download_ca = None
        if download_host_cas and download_host_cas.certificates and name in BUILTIN_AGENTS:
            download_ca = b"".join(download_host_cas.certificates)
        build_stage(container, state, stage, context, (definition.parent, parent) if parent else None,
                    download_ca=download_ca)
    progress.step(f"[internal] verify {name}")
    identity = image_identity(inspect_image(container, stage), stage, name)
    if parent and current_image(container, state, definition.parent) != parent:
        raise SystemExit(f"sbx: cannot verify parent sbx/{definition.parent}:latest for {stage}")
    verify_build_output(stage, identity, definition, parent)
    if current_image(container, state, name) != previous:
        raise SystemExit(f"sbx: binding changed for {latest}")
    # An identical alias cannot prove a delayed tag request has completed.
    if previous and previous["identity"] == identity:
        progress.reused()
        return previous
    progress.step(f"[image] publish {latest}")
    candidate = begin_publication(state, name, previous, stage, identity)
    result = subprocess.run([container, "image", "tag", stage, latest], stdin=subprocess.DEVNULL)
    check_status(result.returncode)
    if current_image(container, state, name) != candidate:
        raise SystemExit(f"sbx: cannot confirm publication of {latest}")
    return candidate
