from collections.abc import Callable
from pathlib import Path
from typing import Never
from uuid import uuid4

from ..host_cas import HostCAs, has_current_host_cas
from ..image.definitions import Definition
from ..image.selection import missing_build, resolve_generation
from ..progress import Lifecycle
from ..runtime.container import Instance, cleanup_disposable, start_disposable
from ..runtime.network import network_executable, start_network
from ..runtime.process import prepare_guest_exec, read_terminal, run_interactive
from ..state import state_lock
from .admission import admit_mounts
from .publish import forward_ports
from .shares import Shares
from .verification import verify_created_generation, verify_guest_mounts, verify_share_image


def launch(
    container: Path, image: str, host_cas: HostCAs | None, checked_workspace: Callable[[], Path],
    effective: dict, policy: bytes | None, on_error: Callable[[str], Never], *,
    definition: Definition | None, guest_args: tuple[str, ...], defaults: dict, use_config: bool,
    checked_shares: Callable[[dict], Shares],
) -> int:
    ports = effective["forward"]
    instance = None
    helper = None
    try:
        terminal = read_terminal()
        network = network_executable()
        sandbox = f"Sandbox  {image}"
        with Lifecycle("Running", is_ephemeral=True, has_ports=bool(ports), reverse=effective["reverse"]) as progress:
            with state_lock("images") as state:
                selection = resolve_generation(container, state, image, host_cas, definition)
                if selection is None:
                    on_error(missing_build(image, use_config))
                base, generation = selection
                workspace = checked_workspace()
                shares = checked_shares(generation)
                candidate = Instance(f"sbx-{uuid4().hex}", uuid4().hex, workspace, generation,
                                     mounts=shares.mounts, forward_agent=shares.forward_agent)

                def check_shares() -> None:
                    if checked_shares(generation) != shares:
                        raise SystemExit(f"sbx: host shares changed for {candidate.name}; review and retry")
                    if shares.additional_sources:
                        checked_workspace()

                progress.operation(sandbox, "Creating", "Created")
                verify_share_image(container, image, candidate)
                with admit_mounts(container, candidate, shares, action="create"):
                    checked_workspace()
                    check_shares()
                    instance = candidate
                    instance.create(container)
                verify_created_generation(container, state, image, base, generation, host_cas)

            def check_admission(expected: str) -> None:
                checked_workspace()
                if not has_current_host_cas(host_cas):
                    on_error(f"host CAs changed or cannot be verified for {instance.name}; check trust and retry")
                if instance.inspect(container, for_launch=True) != expected:
                    raise SystemExit(f"sbx: expected a {expected} container {instance.name}")
                check_shares()

            progress.operation(sandbox, "Starting", "Started")
            with admit_mounts(container, instance, shares, action="start"):
                check_admission("stopped")
                start_disposable(container, instance.name, agent_socket=shares.agent_socket)
                if instance.inspect(container, for_launch=True) != "running":
                    raise SystemExit(f"sbx: expected a running container {instance.name}")
            if shares.forward_agent:
                check_shares()
                instance.prepare_ssh_agent(container)
            checked_workspace()
            progress.operation("Network  gateway", "Starting", "Ready")
            helper = start_network(network, container, instance.name, policy=policy)
            check_admission("running")
            verify_guest_mounts(container, instance.name, shares.mounts)
            checked_workspace()
            if helper.poll() is not None:
                raise SystemExit(f"sbx: network unavailable for {instance.name}")
        command, client_env = prepare_guest_exec(
            container, instance.name, ["/usr/bin/setpriv", "--no-new-privs", "--"],
            [*generation["identity"]["command"], *guest_args],
            environment=defaults.get("env"), git_user=defaults["git_user"],
        )
        with forward_ports(container, instance.name, ports, on_monitoring=progress.monitoring):
            if not guest_args:
                progress.clear_for_guest()
            status = run_interactive(command, workspace, terminal, client_env=client_env)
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
