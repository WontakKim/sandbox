from collections.abc import Callable
import os
from pathlib import Path
from typing import Never

from ..host_cas import get_host_cas
from ..image.generations import has_user_image_record
from ..image.selection import missing_build
from ..runtime.container import container_executable, prepare_runtime
from ..runtime.git import capture_git_user
from ..runtime.process import install_signal_handlers, validate_environment
from ..settings import BUILTIN_IMAGES, NetworkRequest, load_defaults, load_project_defaults, merge_launch_defaults
from ..state import state_lock
from . import ephemeral, persistent
from .verification import ensure_workspace_settings_directory, recheck_workspace, resolve_workspace


def get_defaults(use_config: bool, on_error: Callable[[str], Never]) -> dict:
    try:
        return load_defaults() if use_config else {}
    except (OSError, ValueError) as error:
        on_error(f"cannot load ~/.sbx/config.yaml: {error}")


def get_container() -> Path:
    container = container_executable()
    install_signal_handlers()
    return container


def prepare_container(container: Path) -> None:
    try:
        with state_lock("startup"):
            prepare_runtime(container)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None


def launch(
    directory: str, image: str | None, forward: list[int], reverse: list[int],
    *, guest_args: tuple[str, ...], is_ephemeral: bool, use_config: bool, on_error: Callable[[str], Never],
) -> int:
    workspace, identity = resolve_workspace(directory, on_error)

    def get_project_defaults() -> dict:
        try:
            return load_project_defaults(workspace, identity) if use_config else {}
        except OSError:
            on_error("cannot read .sbx/config.yaml; check permissions and remove symbolic links")
        except ValueError as error:
            on_error(f"cannot load .sbx/config.yaml: {error}")

    host = get_defaults(use_config, on_error)
    project = get_project_defaults()
    request = NetworkRequest(host.get("network"), forward, reverse, project.get("network", {}))
    defaults = merge_launch_defaults(host, project)
    try:
        policy = request.gateway_policy()
    except ValueError as error:
        on_error(str(error))
    if image is None:
        image = defaults.get("default_image", "ubuntu")
    if image not in BUILTIN_IMAGES:
        try:
            if not has_user_image_record(image):
                if is_ephemeral or persistent.retained_instance(image, workspace, use_config) is None:
                    on_error(missing_build(image, use_config))
        except (OSError, ValueError) as error:
            on_error(f"cannot select user image {image!r}: {error}")

    environment = defaults["env"]
    for name, value in environment.items():
        if value is not None:
            continue
        imported = os.environ.get(name)
        if imported is None:
            source = ".sbx/config.yaml" if name in project.get("env", {}) else "~/.sbx/config.yaml"
            on_error(f"env: set {name} on the host or remove its import from {source}")
        environment[name] = imported
    try:
        validate_environment(environment)
    except ValueError as error:
        on_error(f"env: {error}")

    container = get_container()
    settings_directory = ensure_workspace_settings_directory(workspace, identity)
    try:
        host_cas = get_host_cas(defaults, use_config)
    except (OSError, ValueError) as error:
        if not is_ephemeral:
            instance = persistent.retained_instance(image, workspace, use_config)
            if instance:
                raise persistent.stale_trust(instance) from None
        on_error(f"cannot load host CAs: {error}")
    defaults["git_user"] = capture_git_user(defaults.get("git", {}), use_config=use_config)
    prepare_container(container)

    def checked_workspace() -> Path:
        current = recheck_workspace(directory, workspace, identity, on_error)
        ensure_workspace_settings_directory(current, identity, settings_directory)
        if get_project_defaults() != project or get_defaults(use_config, on_error) != host:
            raise SystemExit("sbx: settings changed during launch; review the changes and retry")
        return current

    if is_ephemeral:
        checked_workspace()
        if grants := request.project_grants():
            persistent.confirm_project_start(workspace, grants)
            checked_workspace()
        return ephemeral.launch(
            container, image, host_cas, checked_workspace, request.snapshot()["effective"], policy, on_error,
            guest_args=guest_args, defaults=defaults, use_config=use_config,
        )
    try:
        return persistent.launch(
            container, image, host_cas, identity, checked_workspace, request, policy,
            guest_args=guest_args, defaults=defaults, use_config=use_config,
        )
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
