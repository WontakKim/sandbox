from pathlib import Path

from ..host_cas import HostCAs
from ..progress import Progress
from ..settings import BUILTIN_IMAGES
from .build import build_image
from .definitions import Definition, load_builtin, load_definition
from .generations import current_image
from .trust import build_variant, current_variant


def load_build_definition(name: str) -> Definition:
    return load_builtin(name) if name in BUILTIN_IMAGES else load_definition(name)


def build_selected_image(
    container: Path, state: int, name: str, definition: Definition, host_cas: HostCAs | None,
) -> None:
    with Progress(f"Building {name}", plain=True) as progress:
        base = build_image(container, state, name, definition, progress, download_host_cas=host_cas)
        if host_cas and host_cas.certificates:
            build_variant(container, state, name, base, host_cas, progress)


def missing_build(name: str, use_config: bool) -> str:
    if not use_config:
        return f"no matching build; run `sbx build {name} --no-config` first"
    return (
        "no matching build. If you need a host CA variant, set `trust_host_cas: true` in ~/.sbx/config.yaml first. "
        f"Run `sbx build {name}`. This command ignores workspace settings."
    )


def resolve_generation(container: Path, state: int, name: str, host_cas: HostCAs | None) -> tuple[dict, dict] | None:
    """Resolve ordinary and selected stages under the image lock. Only packaged images can build on launch."""
    base = current_image(container, state, name)
    has_base = base is not None
    with Progress(f"Building {name}") as progress:
        if base is None:
            if name not in BUILTIN_IMAGES:
                return None
            base = build_image(container, state, name, load_builtin(name), progress, download_host_cas=host_cas)
        if host_cas is None or not host_cas.certificates:
            return base, base
        if not has_base:
            progress.step(f"[trust] check host CAs for {name}")
        generation = current_variant(container, state, name, base, host_cas)
        if generation is None:
            if name not in BUILTIN_IMAGES:
                return None
            if has_base:
                progress.step(f"[internal] use base {name}")
                progress.reused()
            generation = build_variant(container, state, name, base, host_cas, progress)
        return base, generation
