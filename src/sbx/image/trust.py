from hashlib import sha256
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..profiles import Profile
from ..progress import Progress
from ..state import read_state, write_state
from .build import build_stage
from .generations import current_image, image_identity, inspect_image, verify_layers


PLATFORM = "linux/arm64"
RECIPE_VERSION = "1"


def variant_key(name: str, base: dict, fingerprint: str) -> str:
    identity = base["identity"]
    fields = (name, identity["index"], identity["manifest"], PLATFORM, fingerprint, RECIPE_VERSION)
    return sha256("\0".join(fields).encode()).hexdigest()


def has_variant_update(state: int, name: str, base: dict, fingerprint: str, generation: dict) -> bool:
    key = variant_key(name, base, fingerprint)
    published = read_state(state, f"trust-{key}")
    return published is not None and published != generation


def _variant_identity(container: Path, name: str, base: dict, stage: str) -> dict:
    row = inspect_image(container, stage)
    identity = image_identity(row, stage, name)
    parent = base["identity"]
    verify_layers(parent, identity, stage)
    if identity["layers"] == parent["layers"]:
        raise SystemExit(f"sbx: missing trust layer for {stage}")
    if identity["command"] != parent["command"]:
        raise SystemExit(f"sbx: unexpected startup command for {stage}")
    original = inspect_image(container, base["stage"])
    if image_identity(original, base["stage"], name) != parent:
        raise SystemExit(f"sbx: ordinary generation changed: {base['stage']}")

    def get_paths(image: dict) -> list[str]:
        env = image["variants"][0]["config"]["config"]["Env"]
        return [item for item in env if item.startswith("PATH=")]

    paths = get_paths(row)
    if len(paths) != 1 or paths != get_paths(original):
        raise SystemExit(f"sbx: unexpected PATH for {stage}")
    return identity


def current_variant(container: Path, state: int, name: str, base: dict, profile: Profile) -> dict | None:
    """Look up an exact variant under the image lock, given a verified ordinary generation."""
    key = variant_key(name, base, profile.fingerprint)
    generation = read_state(state, f"trust-{key}")
    if generation is None:
        return None
    stage = generation.get("stage")
    if not isinstance(stage, str) or not re.fullmatch(rf"sbx/sbx-trust:{key}-[0-9a-f]{{32}}", stage):
        raise SystemExit(f"sbx: invalid trust generation for {name} with profile {profile.name}")
    verify_variant(container, name, base, generation)
    return generation


def verify_variant(container: Path, name: str, base: dict, generation: dict) -> None:
    stage = generation["stage"]
    identity = _variant_identity(container, name, base, stage)
    if generation != {"stage": stage, "identity": identity}:
        raise SystemExit(f"sbx: trust generation changed: {stage}")


def _write_input(path: Path, data: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(data)


def build_variant(container: Path, state: int, name: str, base: dict, profile: Profile, progress: Progress) -> dict:
    """Derive from a verified ordinary generation while holding the image lock."""
    progress.step(f"[profile] build {profile.name} for {name}")
    current_variant(container, state, name, base, profile)
    key = variant_key(name, base, profile.fingerprint)
    stage = f"sbx/sbx-trust:{key}-{uuid4().hex}"
    if inspect_image(container, stage) is not None:
        raise SystemExit(f"sbx: staging image already exists: {stage}")
    with TemporaryDirectory() as context:
        directory = Path(context)
        anchors = "/usr/local/share/ca-certificates/"
        prefix = f"sbx-{profile.fingerprint}-"
        pattern = f"{anchors}{prefix}*.crt"
        recipe = f"FROM {base['stage']}\nUSER root\n"
        for index, (_, data) in enumerate(profile.certificates):
            filename = f"{prefix}{index}.crt"
            _write_input(directory / filename, data)
            recipe += f"COPY {filename} {anchors}\n"
        recipe += (
            f"RUN chmod 0644 {pattern} && /usr/sbin/update-ca-certificates "
            f"&& openssl verify -partial_chain -trusted /etc/ssl/certs/ca-certificates.crt {pattern}\n"
            "USER sandbox\n"
        )
        _write_input(directory / "Containerfile", recipe.encode())
        build_stage(container, state, stage, context)
    progress.step(f"[profile] verify {profile.name} for {name}")
    identity = _variant_identity(container, name, base, stage)
    if current_image(container, state, name) != base:
        raise SystemExit(f"sbx: ordinary image changed: {name}")
    generation = {"stage": stage, "identity": identity}
    progress.step(f"[profile] publish {profile.name} for {name}")
    # No mutable runtime alias: the atomic record alone publishes the retained stage.
    write_state(state, f"trust-{key}", generation)
    return generation
