from pathlib import Path

from ..host_cas import HostCAs
from ..progress import Progress
from ..settings import BUILTIN_IMAGES, is_workspace_image
from .build import build_image
from .definitions import Definition, load_builtin, load_definition
from .generations import current_image
from .trust import build_variant, current_variant


def load_build_definition(name: str) -> Definition:
    return load_builtin(name) if name in BUILTIN_IMAGES else load_definition(name)


def build_selected_image(
    container: Path, state: int, name: str, definition: Definition, host_cas: HostCAs | None,
) -> tuple[dict, dict]:
    """Return the verified ordinary and selected generations under the image lock."""
    with Progress(f"Building {name}", plain=True) as progress:
        base = build_image(container, state, name, definition, progress, download_host_cas=host_cas)
        if host_cas and host_cas.certificates:
            return base, build_variant(container, state, name, base, host_cas, progress)
        return base, base


def missing_build(name: str, use_config: bool) -> str:
    if not use_config:
        return f"no matching build; run `sbx build {name} --no-config` first"
    return (
        "no matching build. If you need a host CA variant, set `trust_host_cas: true` in ~/.sbx/config.yaml first. "
        f"Run `sbx build {name}`. This command ignores workspace settings."
    )


def resolve_generation(
    container: Path, state: int, name: str, host_cas: HostCAs | None, definition: Definition | None = None,
) -> tuple[dict, dict] | None:
    """Resolve ordinary and selected stages under the image lock. Globals require explicit builds."""
    if is_workspace_image(name) != (definition is not None):
        raise SystemExit("sbx: expected a captured definition only for a workspace image")
    automatic = name in BUILTIN_IMAGES or definition is not None
    with Progress(f"Building {name}") as progress:
        if automatic:
            base = build_image(container, state, name, definition or load_builtin(name), progress,
                               download_host_cas=host_cas, automatic=True)
        else:
            base = current_image(container, state, name)
            if base is None:
                return None
        if host_cas is None or not host_cas.certificates:
            return base, base
        if progress.number:
            progress.step(f"[trust] check host CAs for {name}")
        generation = current_variant(container, state, name, base, host_cas)
        if generation is None:
            if not automatic:
                return None
            if not progress.number:
                progress.step(f"[internal] use base {name}")
                progress.reused()
            generation = build_variant(container, state, name, base, host_cas, progress)
        return base, generation
