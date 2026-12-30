from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import stat
from typing import Literal

from ..runtime.container import Instance, validate_share_destination
from ..state import read_state, state_lock, write_state
from .shares import Shares


def _is_additional(destination: str) -> bool:
    try:
        validate_share_destination(destination)
    except ValueError:
        return False
    return True


def _identity(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino]


def _overlap(path: Path, route: list, peer: Path, saved: list, *, allow_equal_directory: bool) -> bool:
    root = route[0]
    other = _identity(peer)
    if saved and saved[0] != other:
        raise SystemExit("sbx: cannot verify share overlap after a mounted host path changed; close affected Processes")
    if root == other:
        return not (allow_equal_directory and stat.S_ISDIR(path.stat().st_mode))
    return (root in saved or other in route or any(root == _identity(parent) for parent in peer.parents)
            or any(other == _identity(parent) for parent in path.parents))


@contextmanager
def admit_mounts(
    container: Path, instance: Instance, shares: Shares, *, action: Literal["create", "start", "join"],
) -> Iterator[None]:
    # Hold the same lock through start on every project, including --no-config launches.
    with state_lock("shares") as state:
        peers = instance.active_peers(container, creating=action == "create")
        # Inspect reports paths, not their mounted inodes or the links used to authorize them.
        routes = {"/workspace": [_identity(instance.workspace)]}
        sources = [(instance.workspace, True, False, routes["/workspace"])]
        hops = shares.builtin_hops + shares.additional_hops
        for mount, root, parents in zip(shares.mounts, shares.mount_ids, hops, strict=True):
            route = [list(root), *map(list, parents)]
            routes[mount.destination] = route
            sources.append((Path(mount.source), mount.is_writable, mount.is_additional, route))
        # A project can name the same root directly while its Mac grant depends on a link elsewhere.
        for grant in shares.mac_grants:
            route = routes[grant.mount.destination]
            route.extend(hop for hop in map(list, grant.hops) if hop not in route)
        previous = read_state(state, "workspaces", "share-routes") or {}
        active = {}
        try:
            for peer in peers:
                token = peer["labels"]["sbx.instance"]
                if token in previous:
                    active[token] = previous[token]
                for mount in peer["mounts"]:
                    destination = mount["destination"]
                    other = _is_additional(destination)
                    saved = active.get(token, {}).get(destination, [])
                    for path, writable, additional, route in sources:
                        if not (additional or other) or (not writable and mount["options"] == ["ro"]):
                            continue
                        if _overlap(path, route, Path(mount["source"]), saved, allow_equal_directory=additional and other):
                            raise SystemExit("sbx: share overlaps a writable host path on another sandbox; "
                                             "close conflicting Processes and retry")
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            raise SystemExit("sbx: cannot verify active sandbox share paths; check running sandboxes") from None
        if action == "start":
            active[instance.token] = routes
            if active != previous:
                write_state(state, "workspaces", "share-routes", active)
        yield
