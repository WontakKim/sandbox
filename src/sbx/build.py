import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from .definitions import Definition, load_definition
from .state import read_state, write_state


def load_builtin(name: str) -> Definition:
    try:
        definition = load_definition(name)
        expected_parent = None if name == "ubuntu" else "ubuntu"
        if definition.parent != expected_parent or definition.files:
            raise ValueError("unexpected packaged parent or COPY inputs")
        return definition
    except (OSError, ValueError) as error:
        raise SystemExit(f"sbx: cannot load packaged image {name}: {error}") from None


def check_status(status: int) -> None:
    if status:
        raise SystemExit(128 - status if status < 0 else status)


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


def image_identity(row: dict | None, reference: str, name: str) -> dict:
    command = ["/bin/bash" if name == "ubuntu" else name]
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
        if not isinstance(startup["Env"], list):
            raise ValueError
        home = [item for item in startup["Env"] if item.startswith("HOME=")]
        if home != ["HOME=/home/sandbox"] or startup["User"] != "sandbox":
            raise ValueError
        if startup.get("Entrypoint") not in (None, []) or startup["Cmd"] != command:
            raise ValueError
        return {"index": index, "manifest": manifest, "layers": layers, "command": command}
    except (KeyError, TypeError, AttributeError, ValueError):
        raise SystemExit(f"sbx: missing or incompatible Linux ARM64 sandbox image: {reference}") from None


def verify_layers(parent: dict, child: dict, stage: str) -> None:
    layers = parent["layers"]
    if child["layers"][:len(layers)] != layers:
        raise SystemExit(f"sbx: cannot verify parent layers for {stage}")


def verify_generation(container: Path, name: str, generation: dict) -> dict:
    stage = generation.get("stage") if isinstance(generation, dict) else None
    if not isinstance(stage, str) or not re.fullmatch(rf"sbx/{name}:[0-9a-f]{{32}}", stage):
        raise SystemExit(f"sbx: invalid generation for sbx/{name}:latest")
    identity = image_identity(inspect_image(container, stage), stage, name)
    if generation.get("identity") != identity:
        raise SystemExit(f"sbx: generation changed for sbx/{name}:latest: {stage}")
    return identity


def current_image(container: Path, state: int, name: str) -> dict | None:
    latest = f"sbx/{name}:latest"
    record = read_state(state, f"image-{name}")
    row = inspect_image(container, latest)
    if record is None:
        if row is not None:
            raise SystemExit(f"sbx: refusing to overwrite unowned image {latest}")
        return None
    pending = set(record) == {"previous", "candidate", "id"}
    if pending and re.fullmatch(r"[0-9a-f]{32}", str(record["id"])):
        current = record["candidate"]
    elif set(record) in ({"current"}, {"current", "consumer"}):
        current = record["current"]
    else:
        raise SystemExit(f"sbx: invalid ownership record for {latest}")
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
        match = re.fullmatch(r"sbx/(claude|codex):[0-9a-f]{32}", str(child))
        if name != "ubuntu" or not match:
            raise SystemExit(f"sbx: invalid consumer of {latest}")
        output = image_identity(inspect_image(container, child), child, match[1])
        verify_layers(identity, output, child)
    if pending or "consumer" in record:
        write_state(state, f"image-{name}", {"current": current})
    return current


def build_image(container: Path, state: int, name: str, definition: Definition) -> dict:
    latest = f"sbx/{name}:latest"
    previous = current_image(container, state, name)
    parent = None
    if definition.parent:
        parent = current_image(container, state, definition.parent)
        if parent is None:
            parent = build_image(container, state, definition.parent, load_builtin(definition.parent))
    stage = f"sbx/{name}:{uuid4().hex}"
    if inspect_image(container, stage) is not None:
        raise SystemExit(f"sbx: staging image already exists: {stage}")
    with TemporaryDirectory() as context:
        path = Path(context) / "Containerfile"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(definition.recipe)
        if parent:
            write_state(state, "image-ubuntu", {"current": parent, "consumer": stage})
        result = subprocess.run([
            container, "build", "--platform", "linux/arm64", "--tag", stage,
            "--file", path, context,
        ], stdin=subprocess.DEVNULL)
        if parent and result.returncode >= 0:
            write_state(state, "image-ubuntu", {"current": parent})
        check_status(result.returncode)
    identity = image_identity(inspect_image(container, stage), stage, name)
    if parent:
        if current_image(container, state, "ubuntu") != parent:
            raise SystemExit(f"sbx: cannot verify parent sbx/ubuntu:latest for {stage}")
        verify_layers(parent["identity"], identity, stage)
    if current_image(container, state, name) != previous:
        raise SystemExit(f"sbx: binding changed for {latest}")
    # An identical alias cannot prove a delayed tag request has completed.
    if previous and previous["identity"] == identity:
        return previous
    candidate = {"stage": stage, "identity": identity}
    key = f"image-{name}"
    write_state(state, key, {"previous": previous, "candidate": candidate, "id": uuid4().hex})
    result = subprocess.run([container, "image", "tag", stage, latest], stdin=subprocess.DEVNULL)
    check_status(result.returncode)
    if current_image(container, state, name) != candidate:
        raise SystemExit(f"sbx: cannot confirm publication of {latest}")
    return candidate
