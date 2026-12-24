from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Never
from uuid import uuid4

from ..image.selection import missing_build, resolve_generation
from ..profiles import Profile
from ..progress import Lifecycle
from ..runtime.container import Instance, cleanup_disposable, run_transition
from ..runtime.network import network_executable, start_network
from ..runtime.process import read_terminal, run_interactive
from ..state import state_lock
from .publish import publish_ports
from .verification import has_matching_profile, verify_created_generation


def launch(
    container: Path, image: str | None, profile: Profile | None, checked_workspace: Callable[[], Path],
    ports: list[int], on_error: Callable[[str], Never],
) -> int:
    instance = None
    helper = None
    try:
        terminal = read_terminal()
        network = network_executable()
        generation = None
        sandbox = f"Sandbox  {image or 'ubuntu:24.04'}"
        with Lifecycle("Running", is_ephemeral=True, has_ports=bool(ports)) as progress:
            with state_lock("images") if image else nullcontext() as state:
                if image:
                    selection = resolve_generation(container, state, image, profile)
                    if selection is None:
                        on_error(missing_build(image, profile))
                    base, generation = selection
                workspace = checked_workspace()
                instance = Instance(f"sbx-{uuid4().hex}", uuid4().hex, workspace, generation)
                progress.operation(sandbox, "Creating", "Created")
                instance.create(container)
                if image:
                    verify_created_generation(container, state, image, base, generation, profile)

            def check_admission() -> None:
                checked_workspace()
                if profile is None:
                    return
                try:
                    is_current = has_matching_profile(profile.name, profile.fingerprint)
                except (OSError, ValueError) as error:
                    on_error(f"cannot recheck profile for {instance.name}: {error}")
                if not is_current:
                    on_error(f"profile changed for {instance.name}; check the profile and retry")

            check_admission()
            progress.operation(sandbox, "Starting", "Started")
            run_transition(container, "start", instance.name)
            if instance.inspect(container, for_launch=True) != "running":
                raise SystemExit(f"sbx: expected a running container {instance.name}")
            progress.operation("Network  gateway", "Starting", "Ready")
            helper = start_network(network, container, instance.name)
            check_admission()
            if helper.poll() is not None:
                raise SystemExit(f"sbx: network unavailable for {instance.name}")
        command = [container, "exec", "-it", instance.name, "/usr/bin/setpriv"]
        if generation is None:
            command.append("--bounding-set=-net_admin")
        guest = generation["identity"]["command"] if generation else ["/bin/bash"]
        with publish_ports(container, instance.name, ports, on_monitoring=progress.monitoring):
            status = run_interactive([*command, "--no-new-privs", "--", *guest], workspace, terminal)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
    finally:
        if instance is not None:
            with Lifecycle("Removing") as progress:
                progress.resume()
                progress.operation(sandbox, "Removing", "Removed")
                cleaned = cleanup_disposable(container, instance)
                progress.has_failed = not cleaned
            if not cleaned and helper is not None:
                helper.kill()
                helper.wait()
    return status or int(not cleaned)
