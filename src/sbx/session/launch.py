from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Never

from ..image.generations import has_user_image_record
from ..image.selection import missing_build
from ..profiles import Profile, capture_profile
from ..runtime.container import container_executable, prepare_runtime
from ..runtime.process import install_signal_handlers
from ..settings import BUILTIN_IMAGES, load_defaults
from ..state import state_lock
from . import ephemeral, persistent
from .verification import recheck_workspace, resolve_workspace


def resolve_selection(
    image: str | None, profiles: list[str | None] | None, on_error: Callable[[str], Never],
    *, use_config: bool, persistent_workspace: Path | None = None,
) -> tuple[str, Profile | None]:
    if profiles and len(profiles) > 1:
        on_error("specify a profile option only once")
    profile_name = profiles[0] if profiles else None
    if not use_config and profile_name is not None:
        on_error("--no-config cannot be combined with --profile")
    try:
        defaults = load_defaults() if use_config else {}
    except (OSError, ValueError) as error:
        on_error(f"cannot load ~/.sandbox/config.yaml: {error}")
    if image is None:
        image = defaults.get("default_image", "ubuntu")
    if profile_name is None:
        return image, None
    try:
        return image, capture_profile(profile_name)
    except (OSError, ValueError) as error:
        if persistent_workspace is not None:
            instance = persistent.retained_instance(image, persistent_workspace, profile_name)
            if instance:
                raise persistent.stale_trust(instance) from None
        on_error(f"cannot load profile {profile_name!r}: {error}")


def get_container(*, should_prepare: bool = True) -> Path:
    container = container_executable()
    install_signal_handlers()
    if not should_prepare:
        return container
    try:
        with state_lock("startup"):
            prepare_runtime(container)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
    return container


def launch(
    directory: str, image: str | None, profiles: list[str | None] | None, ports: list[int],
    *, is_ephemeral: bool, use_config: bool, on_error: Callable[[str], Never],
) -> int:
    workspace, identity = resolve_workspace(directory, on_error)
    image, profile = resolve_selection(
        image, profiles, on_error, use_config=use_config, persistent_workspace=None if is_ephemeral else workspace,
    )
    if image not in BUILTIN_IMAGES:
        try:
            if not has_user_image_record(image):
                name = profile.name if profile else None
                if is_ephemeral or persistent.retained_instance(image, workspace, name) is None:
                    on_error(missing_build(image, profile))
        except (OSError, ValueError) as error:
            on_error(f"cannot select user image {image!r}: {error}")

    container = get_container()
    checked_workspace = partial(recheck_workspace, directory, workspace, identity, on_error)
    if is_ephemeral:
        return ephemeral.launch(container, image, profile, checked_workspace, ports, on_error)
    try:
        return persistent.launch(container, image, profile, identity, checked_workspace, ports)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
