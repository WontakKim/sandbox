import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from .definitions import FILE_NAME, Definition, load_definition
from .profiles import Profile
from .settings import BUILTIN_IMAGES, validate_user_name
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


def is_image_path(value: str) -> bool:
    path = Path(value)
    return path.anchor == "/" and ".." not in path.parts and not path.is_relative_to("/workspace")


def get_session_command(startup: dict, name: str) -> list[str]:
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
        command = get_session_command(startup, name)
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
        match = re.fullmatch(r"sbx/([^:]+):[0-9a-f]{32}", str(child))
        if not match:
            raise SystemExit(f"sbx: invalid consumer of {latest}")
        if name != "ubuntu" or match[1] not in ("claude", "codex"):
            try:
                validate_user_name(match[1])
            except ValueError:
                raise SystemExit(f"sbx: invalid consumer of {latest}") from None
        output = image_identity(inspect_image(container, child), child, match[1])
        verify_layers(identity, output, child)
    if pending or "consumer" in record:
        write_state(state, f"image-{name}", {"current": current})
    return current


def build_stage(
    container: Path, state: int, stage: str, context: str, parent: tuple[str, dict] | None = None,
    *, download_ca: bytes | None = None,
) -> None:
    """Use one private cache under the images lock, never Apple's shared builder."""
    builder = shutil.which("sbx-builder")
    network = shutil.which("sbx-network")
    if not builder or not network:
        raise SystemExit("sbx: install sbx-builder and sbx-network on PATH before building")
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
        write_state(state, f"image-{name}", {"current": generation, "consumer": stage})
    stdin = subprocess.DEVNULL if download_ca is None else None
    result = subprocess.run(command, env=env, input=download_ca, stdin=stdin)
    if parent and result.returncode >= 0:
        write_state(state, f"image-{name}", {"current": generation})
    check_status(result.returncode)


def build_image(
    container: Path, state: int, name: str, definition: Definition, *, download_profile: Profile | None = None,
) -> dict:
    latest = f"sbx/{name}:latest"
    previous = current_image(container, state, name)
    parent = None
    if definition.parent:
        parent = current_image(container, state, definition.parent)
        if parent is None:
            if definition.parent not in BUILTIN_IMAGES:
                raise SystemExit(f"sbx: missing parent; run `sbx build {definition.parent} --no-profile` first")
            parent = build_image(container, state, definition.parent, load_builtin(definition.parent))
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
        if download_profile and name in ("claude", "codex") and previous is None:
            download_ca = b"\n".join(data for _, data in download_profile.certificates)
        build_stage(container, state, stage, context, (definition.parent, parent) if parent else None,
                    download_ca=download_ca)
    identity = image_identity(inspect_image(container, stage), stage, name)
    if parent:
        if current_image(container, state, definition.parent) != parent:
            raise SystemExit(f"sbx: cannot verify parent sbx/{definition.parent}:latest for {stage}")
        verify_layers(parent["identity"], identity, stage)
    command = definition.get_command()
    if command is None and parent:
        command = parent["identity"]["command"]
    if command and identity["command"] != command:
        raise SystemExit(f"sbx: unexpected startup command for {stage}")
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
