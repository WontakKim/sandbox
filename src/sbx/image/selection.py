from pathlib import Path

from ..profiles import Profile
from ..settings import BUILTIN_IMAGES
from .build import build_image
from .definitions import Definition, load_builtin, load_definition
from .generations import current_image
from .trust import build_variant, current_variant


def load_build_definition(name: str) -> Definition:
    return load_builtin(name) if name in BUILTIN_IMAGES else load_definition(name)


def build_selected_image(container: Path, state: int, name: str, definition: Definition, profile: Profile | None) -> None:
    if profile is None:
        build_image(container, state, name, definition)
        return
    base = current_image(container, state, name)
    if base is None:
        base = build_image(container, state, name, definition, download_profile=profile)
    build_variant(container, state, name, base, profile)


def missing_build(name: str, profile: Profile | None) -> str:
    flag = f"-p {profile.name}" if profile else "--no-profile"
    return f"no matching build; run `sbx build {name} {flag}` first"


def resolve_generation(container: Path, state: int, name: str, profile: Profile | None) -> tuple[dict, dict] | None:
    """Resolve ordinary and selected stages under the image lock. Only packaged images can build on launch."""
    base = current_image(container, state, name)
    if base is None:
        if name not in BUILTIN_IMAGES:
            return None
        base = build_image(container, state, name, load_builtin(name), download_profile=profile)
    if profile is None:
        return base, base
    generation = current_variant(container, state, name, base, profile)
    if generation is None:
        if name not in BUILTIN_IMAGES:
            return None
        generation = build_variant(container, state, name, base, profile)
    return base, generation
