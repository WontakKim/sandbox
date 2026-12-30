import json
import os
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from ..diagnostics import DiagnosticError
from ..runtime.process import check_status
from ..settings import BUILTIN_AGENTS, BUILTIN_IMAGES, is_image_path, is_workspace_image, validate_user_name
from ..state import has_state, read_state, write_state
from .definitions import FILE_NAME, Definition


def inspect_image(container: Path, reference: str) -> dict | None:
    result = subprocess.run(
        [container, "image", "inspect", reference], stdin=subprocess.DEVNULL, capture_output=True,
    )
    if result.returncode < 0:
        check_status(result.returncode)
    missing = f"Error: image not found: {reference}\n".encode()
    is_missing = result.returncode == 1 and not result.stdout and result.stderr == missing
    if result.returncode and not is_missing:
        raise SystemExit(f"sbx: cannot inspect {reference}: {result.stderr.decode(errors='replace').strip()}")
    listing = subprocess.run(
        [container, "image", "list", "--format", "json"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    )
    check_status(listing.returncode)
    try:
        rows = json.loads(listing.stdout)
        if not isinstance(rows, list):
            raise ValueError
        names = (reference, f"docker.io/{reference}")
        matches = [row for row in rows if row["configuration"]["name"] in names]
        if is_missing and not matches:
            return None
        if not is_missing and len(matches) == 1 and json.loads(result.stdout) == matches:
            return matches[0]
    except (KeyError, TypeError, ValueError):
        raise SystemExit(f"sbx: invalid image information for {reference}") from None
    raise SystemExit(f"sbx: inconsistent image information for {reference}")


def get_image_command(startup: dict, name: str) -> list[str]:
    env = startup["Env"]
    if not isinstance(env, list) or any("=" not in item or "\0" in item for item in env):
        raise ValueError
    home, = [item for item in env if item.startswith("HOME=")]
    path, = [item.removeprefix("PATH=") for item in env if item.startswith("PATH=")]
    if home != "HOME=/home/sandbox" or startup["User"] != "sandbox":
        raise ValueError
    if not all(is_image_path(directory) for directory in path.split(":")):
        raise ValueError
    command = startup["Cmd"]
    if startup.get("Entrypoint") not in (None, []) or not isinstance(command, list) or not command:
        raise ValueError
    if not all(re.fullmatch(r"[a-zA-Z0-9_./-]+", arg) for arg in command):
        raise ValueError
    if not re.fullmatch(FILE_NAME, os.path.basename(command[0])):
        raise ValueError
    if "/" in command[0] and not is_image_path(command[0]):
        raise ValueError
    if name in BUILTIN_IMAGES and command != ["/bin/bash" if name == "ubuntu" else name]:
        raise ValueError
    return command


def image_identity(row: dict | None, reference: str, name: str) -> dict:
    try:
        index = row["configuration"]["descriptor"]["digest"]
        variant, = row["variants"]
        manifest = variant["digest"]
        config = variant["config"]
        layers = config["rootfs"]["diff_ids"]
        startup = config["config"]
        if config["rootfs"]["type"] != "layers" or not isinstance(layers, list) or not layers:
            raise ValueError
        if index != "sha256:" + row["id"]:
            raise ValueError
        if not all(re.fullmatch(r"sha256:[0-9a-f]{64}", value) for value in (index, manifest, *layers)):
            raise ValueError
        for platform in (variant["platform"], config):
            if platform["architecture"] != "arm64" or platform["os"] != "linux":
                raise ValueError
        command = get_image_command(startup, name)
        return {"index": index, "manifest": manifest, "layers": layers, "command": command}
    except (KeyError, TypeError, AttributeError, ValueError):
        image = f"Linux ARM64 sandbox image: {reference}"
        if row is None:
            terminal = f"missing {image}. Check local tags with container image list."
        else:
            terminal = f"incompatible {image}. Check its metadata with container image inspect."
        raise DiagnosticError(f"missing or incompatible {image}", terminal=terminal) from None


def verify_layers(parent: dict, child: dict, stage: str) -> None:
    layers = parent["layers"]
    if child["layers"][:len(layers)] != layers:
        raise SystemExit(f"sbx: cannot verify parent layers for {stage}")


def verify_build_output(stage: str, identity: dict, definition: Definition, parent: dict | None) -> None:
    if parent:
        verify_layers(parent["identity"], identity, stage)
    command = definition.get_command()
    if command is None and parent:
        command = parent["identity"]["command"]
    if command and identity["command"] != command:
        raise SystemExit(f"sbx: unexpected startup command for {stage}")


def verify_generation(container: Path, name: str, generation: dict) -> dict:
    stage = generation.get("stage") if isinstance(generation, dict) else None
    if not isinstance(stage, str) or not re.fullmatch(rf"sbx/{name}:[0-9a-f]{{32}}", stage):
        raise SystemExit(f"sbx: invalid generation for sbx/{name}:latest")
    identity = image_identity(inspect_image(container, stage), stage, name)
    if generation.get("identity") != identity:
        raise SystemExit(f"sbx: generation changed for sbx/{name}:latest: {stage}")
    return identity


def has_user_image_record(name: str) -> bool:
    validate_user_name(name)
    return has_state("images", f"image-{name}")


def has_image_update(state: int, name: str, base: dict) -> bool:
    record = read_state(state, "images", "image-" + name) or {}
    return record.get("current", base) != base


def read_image_record(state: int, name: str) -> dict | None:
    record = read_state(state, "images", f"image-{name}")
    if record is None:
        return None
    inputs = record.get("inputs")
    if not isinstance(inputs, str) or not re.fullmatch(r"[0-9a-f]{64}", inputs):
        raise SystemExit(f"sbx: invalid build identity for {name}")
    if set(record) == {"previous", "candidate", "id", "inputs"}:
        if isinstance(record["id"], str) and re.fullmatch(r"[0-9a-f]{32}", record["id"]):
            return record
    elif set(record) in ({"current", "inputs"}, {"current", "inputs", "consumer"}):
        if isinstance(record["current"], dict):
            return record
    raise SystemExit(f"sbx: invalid ownership record for sbx/{name}:latest")


def get_build_identity(state: int, name: str) -> str:
    record = read_image_record(state, name)
    if record is None:
        raise SystemExit(f"sbx: missing build identity for {name}")
    return record["inputs"]


def record_consumer(state: int, name: str, generation: dict, stage: str) -> None:
    inputs = get_build_identity(state, name)
    write_state(state, "images", f"image-{name}", {"current": generation, "consumer": stage, "inputs": inputs})


def record_current(state: int, name: str, generation: dict, inputs: str) -> None:
    write_state(state, "images", f"image-{name}", {"current": generation, "inputs": inputs})


def begin_publication(
    state: int, name: str, previous: dict | None, stage: str, identity: dict, inputs: str,
) -> dict:
    candidate = {"stage": stage, "identity": identity}
    key = f"image-{name}"
    write_state(state, "images", key, {
        "previous": previous, "candidate": candidate, "id": uuid4().hex, "inputs": inputs,
    })
    return candidate


def current_image(container: Path, state: int, name: str) -> dict | None:
    """Verify ownership and reconcile completed transitions under the image lock."""
    latest = f"sbx/{name}:latest"
    record = read_image_record(state, name)
    row = inspect_image(container, latest)
    if record is None:
        if row is not None:
            raise SystemExit(f"sbx: refusing to overwrite unowned image {latest}")
        return None
    pending = "candidate" in record
    current = record["candidate"] if pending else record["current"]
    identity = image_identity(row, latest, name)
    if verify_generation(container, name, current) != identity:
        raise SystemExit(f"sbx: cannot verify ownership of {latest}")
    if pending and record["previous"] is not None:
        previous = verify_generation(container, name, record["previous"])
        if previous == identity:
            raise SystemExit(f"sbx: ambiguous publication of {latest}")
    if "consumer" in record:
        # A lost launcher can leave a client resolving FROM. Its unique output proves
        # consumption finished, but never authorizes publication of that child.
        child = record["consumer"]
        match = re.fullmatch(r"sbx/([^:]+):[0-9a-f]{32}", str(child))
        if not match:
            raise SystemExit(f"sbx: invalid consumer of {latest}")
        if name != "ubuntu" or match[1] not in BUILTIN_AGENTS:
            try:
                if not is_workspace_image(match[1]):
                    validate_user_name(match[1])
            except ValueError:
                raise SystemExit(f"sbx: invalid consumer of {latest}") from None
        output = image_identity(inspect_image(container, child), child, match[1])
        verify_layers(identity, output, child)
    if pending or "consumer" in record:
        record_current(state, name, current, record["inputs"])
    return current
