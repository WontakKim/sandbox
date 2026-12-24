from pathlib import Path

from ..profiles import Profile
from ..progress import Progress
from ..settings import BUILTIN_IMAGES
from .build import build_image
from .definitions import Definition, load_builtin, load_definition
from .generations import current_image
from .trust import build_variant, current_variant


def load_build_definition(name: str) -> Definition:
    return load_builtin(name) if name in BUILTIN_IMAGES else load_definition(name)


def build_selected_image(container: Path, state: int, name: str, definition: Definition, profile: Profile | None) -> None:
    with Progress(f"Building {name}", plain=True) as progress:
        if profile is None:
            build_image(container, state, name, definition, progress)
            return
        progress.step(f"[internal] resolve base {name}")
        base = current_image(container, state, name)
        if base is None:
            base = build_image(container, state, name, definition, progress, download_profile=profile)
        else:
            progress.reused()
        build_variant(container, state, name, base, profile, progress)


def missing_build(name: str, profile: Profile | None) -> str:
    flag = f"-p {profile.name}" if profile else "--no-profile"
    return f"no matching build; run `sbx build {name} {flag}` first"


def resolve_generation(container: Path, state: int, name: str, profile: Profile | None) -> tuple[dict, dict] | None:
    """Resolve ordinary and selected stages under the image lock. Only packaged images can build on launch."""
    base = current_image(container, state, name)
    has_base = base is not None
    with Progress(f"Building {name}") as progress:
        if base is None:
            if name not in BUILTIN_IMAGES:
                return None
            base = build_image(container, state, name, load_builtin(name), progress, download_profile=profile)
        if profile is None:
            return base, base
        if not has_base:
            progress.step(f"[profile] check {profile.name} for {name}")
        generation = current_variant(container, state, name, base, profile)
        if generation is None:
            if name not in BUILTIN_IMAGES:
                return None
            if has_base:
                progress.step(f"[internal] use base {name}")
                progress.reused()
            generation = build_variant(container, state, name, base, profile, progress)
        return base, generation
