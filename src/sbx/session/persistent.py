from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from difflib import unified_diff
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

from ..diagnostics import DiagnosticError, format_diagnostic, is_terminal as is_terminal_stream, write_diagnostic
from ..host_cas import HostCAs, get_host_cas, has_current_host_cas
from ..image.generations import has_image_update, verify_generation
from ..image.selection import missing_build, resolve_generation
from ..image.trust import has_variant_update, verify_variant
from ..progress import Lifecycle
from ..runtime.container import BindMount, Instance, active_peers, run_transition
from ..runtime.disk import Disk, ProvisionRejected, is_generation, provision, runtime_executable
from ..runtime.network import network_executable, start_network
from ..runtime.process import read_terminal
from ..settings import NetworkRequest, is_network_snapshot, load_defaults, load_project_defaults, merge_launch_defaults
from ..state import check_private_file, get_entry_info, get_private_root, read_state, state_lock, write_state
from ..terminal import print_table
from .admission import admit_mounts
from .client import ClientNotStarted, remove_receipt, run_guest, verify_started
from .publish import report_conflicts, start_monitor
from .shares import ShareGrant, Shares
from .targets import target_kinds, verify_retained_targets
from .verification import verify_created_generation, verify_session_mounts, verify_share_image


FULL_ID = re.compile(r"sbx-p-(?P<short>[0-9a-f]{12})[0-9a-f]{20}")


def is_live(state: int, nonce: str) -> bool:
    fd = os.open(nonce + ".lease", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
    try:
        check_private_file(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


@contextmanager
def open_lease(state: int, key: str) -> Iterator[int]:
    fd = os.open(key + ".lease", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=state)
    try:
        check_private_file(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def start_gateway(
    network: Path, container: Path, state: int, name: str, policy: bytes | None, ports: list[int],
) -> None:
    def on_ready(gateway: int) -> None:
        if ports:
            with open_lease(state, "forward-" + name) as lease:
                start_monitor(container, name, ports, gateway, lease)

    with open_lease(state, "network-" + name) as lease:
        start_network(network, container, name, policy=policy, errors=lease, on_ready=on_ready)


def check_gateway(state: int, name: str, ports: list[int]) -> None:
    if not is_live(state, "network-" + name):
        raise SystemExit(f"sbx: network unavailable for {name}")
    if ports and not is_live(state, "forward-" + name):
        raise SystemExit(f"sbx: port monitor unavailable for {name}; close all sessions and retry")


def check_stopped_gateway(state: int, name: str) -> None:
    for key in ("network-" + name, "forward-" + name):
        with suppress(FileNotFoundError):
            if is_live(state, key):
                raise SystemExit(f"sbx: network still active for stopped sandbox {name}")


def release_gateway(state: int, name: str) -> None:
    deadline = time.monotonic() + 5
    for key in ("forward-" + name, "network-" + name):
        with suppress(FileNotFoundError):
            while is_live(state, key):
                if time.monotonic() >= deadline:
                    raise SystemExit(f"sbx: network still active after stopping {name}")
                time.sleep(0.02)
            os.unlink(key + ".lease", dir_fd=state)


def fingerprint(value: dict) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def read_project(state: int, key: str) -> dict | None:
    record = read_state(state, key)
    if record is None:
        return None
    # Bind even the mutable session list to its key. A truncated or damaged
    # record must not turn a lost lease into an apparently idle disk.
    if record.pop("checksum", None) != fingerprint({key: record}):
        raise SystemExit(f"sbx: corrupt sandbox state for {key}")
    try:
        instance = record["instance"]
        name = instance["id"]
        project = instance["project"]
        run = record["run_id"]
        if "last_run" in record and not re.fullmatch(r"sbx-r-[0-9a-f]{32}", record["last_run"]):
            raise ValueError
        sessions = record["sessions"]
        intent = record["intent"]
        operation = None if intent is None else intent["operation"]
        fields = {"instance", "disk", "history", "accepted", "sessions", "run_id", "intent", "last_run"}
        if run is not None:
            fields.update(("shares", "network", "share_approvals"))
        if record.keys() - fields or instance.keys() - {
            "id", "token", "project", "generation", "device", "inode", "base", "trust",
        }:
            raise ValueError
        if intent is not None and (
            not isinstance(operation, str) or intent.keys() != {"id", "operation"}
            or not re.fullmatch(r"[0-9a-f]{32}", intent["id"])
        ):
            raise ValueError
        if (not FULL_ID.fullmatch(name) or not re.fullmatch(r"[0-9a-f]{32}", instance["token"])
                or project_identity(project["image"], Path(project["workspace"]), project["use_config"]) != (key, project)
                or not isinstance(project["use_config"], bool) or not Path(project["workspace"]).is_absolute()
                or not all(type(instance[field]) is int for field in ("device", "inode"))
                or not is_generation(instance["generation"]) or "trust" not in instance
                or ("base" in instance and not is_generation(instance["base"]))
                or not isinstance(record.get("share_approvals", {}), dict)
                or not isinstance(record["accepted"], dict) or not isinstance(record["history"], dict)
                or any(not path.startswith("/") or kind not in ("file", "directory")
                       for path, kind in record["history"].items())
                or not isinstance(sessions, list) or len(sessions) != len(set(sessions))
                or not all(re.fullmatch(r"[0-9a-f]{32}", nonce) for nonce in sessions)):
            raise ValueError
        if run is None:
            if sessions or operation not in (None, "provision", "remove") or "shares" in record:
                raise ValueError
        elif (not re.fullmatch(r"sbx-r-[0-9a-f]{32}", run)
              or operation not in (None, "create", "start", "admit", "stop", "delete")):
            raise ValueError
        else:
            make_instance(record)
        if operation != "provision":
            disk = get_disk(record)
            if type(disk.device) is not int or type(disk.inode) is not int:
                raise ValueError
    except (AttributeError, KeyError, ValueError, TypeError):
        raise SystemExit(f"sbx: unsupported or invalid sandbox state for {key}; "
                         "preserve the disk and check the CLI version") from None
    index = {"key": key, "token": instance["token"]}
    saved = read_state(state, name)
    if saved != index and not (operation == "remove" and saved == {**index, "removed": True}
                               and get_entry_info(name + ".ext4", dir_fd=state) is None):
        raise SystemExit(f"sbx: inconsistent ownership index for {name}")
    return record


def reject_orphan(state: int, key: str) -> None:
    # A lost project record must not authorize a new disk for an existing reservation.
    for path in os.listdir(state):
        if not FULL_ID.fullmatch(path[:-5]):
            continue
        if path.endswith(".json"):
            index = read_state(state, path[:-5])
            if index and index.get("key") == key and index.get("removed") is not True:
                raise SystemExit("sbx: cannot verify disk ownership; preserve ~/.sbx/state and check sbx ls")
        elif path.endswith(".ext4"):
            index = read_state(state, path[:-5])
            if not index or index.get("removed"):
                raise SystemExit("sbx: cannot verify disk ownership; preserve ~/.sbx/state and check sbx ls")


def save_project(state: int, key: str, record: dict) -> None:
    write_state(state, key, {**record, "checksum": fingerprint({key: record})})


def reserve_id(state: int, key: str, instance: dict) -> None:
    # Never reuse a disk ID, even after deletion. The subsequent create intent
    # fsyncs this same directory before the ID can reach Apple Container.
    fd = os.open(instance["id"] + ".json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=state)
    with os.fdopen(fd, "w") as file:
        check_private_file(fd)
        json.dump({"key": key, "token": instance["token"]}, file)
        file.flush()
        os.fsync(fd)


def parse_id(value: str) -> str:
    if not FULL_ID.fullmatch(value) and not re.fullmatch(r"[0-9a-f]{12}", value):
        raise ValueError("expected a full persistent ID or 12 lowercase hexadecimal digits")
    return value


def group_reserved_ids(state: int) -> dict[str, list[str]]:
    # Deleted disks keep their reservations so an old short ID cannot select a new disk.
    by_prefix: dict[str, list[str]] = {}
    for path in os.listdir(state):
        if path.endswith(".json") and (match := FULL_ID.fullmatch(path[:-5])):
            by_prefix.setdefault(match["short"], []).append(match[0])
    return by_prefix


def resolve_id(state: int, value: str) -> str:
    if FULL_ID.fullmatch(value):
        return value
    matches = group_reserved_ids(state).get(value, [])
    if not matches:
        raise SystemExit(f"sbx: unknown persistent ID {value}")
    if len(matches) > 1:
        raise SystemExit(f"sbx: ambiguous persistent ID {value}; use the full ID from sbx ls")
    return matches[0]


PROJECT_COLORS = {
    "stopped": "dim", "running": "green", "unknown": "yellow", "missing": "red",
    "update": "yellow", "stale-trust": "red",
}


def display_workspace(value: str) -> str:
    workspace = Path(value)
    home = Path.home()
    return str(Path("~") / workspace.relative_to(home)) if workspace.is_relative_to(home) else value


def trust_mode(instance: dict) -> str:
    project = instance["project"]
    if not project["use_config"]:
        return "bare"
    return "host" if instance["trust"] is not None else "off"


def project_access(
    workspace: Path, grants: dict[str, list[int]], shares: tuple[ShareGrant, ...],
    *, replacements: tuple[ShareGrant, ...] = (),
) -> str:
    def describe(grant: ShareGrant) -> str:
        mount = grant.mount
        mode = "read-write" if mount.is_writable else "read-only"
        label = "Replaced Mac" if grant in replacements else "Mac"
        return (f"{label} {mount.kind} ({mode}): {json.dumps(grant.source)} resolves to {json.dumps(mount.source)}"
                f" -> guest {json.dumps(mount.destination)}\n")

    prompt = "".join(describe(grant) for grant in replacements if grant not in shares)
    if grants or shares:
        prompt += f"Project access requests from .sbx/config.yaml in {json.dumps(str(workspace))}:\n"
        prompt += "".join(map(describe, shares))
    if shares or replacements:
        prompt += "Guest processes can read and copy shared data.\n"
        if any(grant.mount.is_writable for grant in shares + replacements):
            prompt += "They can also modify or delete data on your Mac through read-write shares.\n"
    if ports := grants.get("forward"):
        prompt += (f"Forward TCP {', '.join(map(str, ports))}: any local Mac client can reach guest services "
                   "on these ports.\n")
    if ports := grants.get("reverse"):
        prompt += (f"Reverse TCP {', '.join(map(str, ports))}: any guest process can reach Mac 127.0.0.1 "
                   "on these ports, even under outbound deny.\n")
    return prompt


def read_confirmation(prompt: str) -> str:
    try:
        if sys.stderr.write(prompt) != len(prompt):
            raise SystemExit("sbx: cannot display confirmation")
        sys.stderr.flush()
        return sys.stdin.readline()
    except (OSError, ValueError):
        raise SystemExit("sbx: cannot confirm; retry in a terminal") from None


def confirm_project_start(access: str, *, replacing: bool = False) -> None:
    if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
        if replacing:
            raise SystemExit("sbx: replacement sources require approval in a terminal")
        raise SystemExit("sbx: project access requests require approval in a terminal")
    question = ("Accept the replacement sources for this disk and allow this access until the VM stops?"
                if replacing else "Allow this access until the VM stops?")
    prompt = access + question + " [y/N] "
    if read_confirmation(prompt).lower() not in ("y\n", "yes\n"):
        raise SystemExit("sbx: cancelled")


def confirm(record: dict, status: str, action: str, *, access: str = "") -> None:
    instance = record["instance"]
    name = instance["id"]
    if not is_terminal_stream(sys.stdin):
        raise SystemExit(f"sbx: confirmation for {name} requires a terminal")
    if sys.stderr is None or sys.stderr.closed:
        raise SystemExit(f"sbx: cannot display confirmation for {name}")
    if sys.stderr.isatty():
        project = instance["project"]
        row = (name, project["image"], trust_mode(instance), status, display_workspace(project["workspace"]))
        # Allow 24 columns for the workspace alongside a full ID and the standard labels.
        print_table(("ID", "IMAGE", "TRUST", "STATE", "WORKSPACE"), [row],
                    status_colors=PROJECT_COLORS, stack_below=90, stderr=True)
        if action in ("force", "restart"):
            warning = (
                f"Active sessions: {len(record['sessions'])}. Stopping will end all sessions and background processes. "
                "You may lose unsaved work. sbx will keep the guest disk."
            )
            if action == "restart":
                warning += (" A successful restart opens one new session with the new settings. "
                            "Checks can fail after stopping the VM. Previous sessions won't be restored.")
        elif action == "recover":
            warning = "Stopping may kill unseen jobs."
        else:
            warning = "This permanently deletes the guest disk, not the host workspace."
        warning = format_diagnostic(warning, is_warning=True) + "\n"
    elif action in ("force", "restart"):
        raise SystemExit(f"sbx: confirmation for {name} requires stderr on a terminal")
    else:
        warning = "Stopping may kill unobserved jobs. " if action == "recover" else "Permanently discard the guest disk. "
    question = "Restart sandbox and apply changes? [y/N] " if action == "restart" else f"Type {name} to confirm: "
    if access:
        question = "Restart sandbox and grant this access until the VM stops? [y/N] "
    answer = read_confirmation(warning + access + question)
    is_confirmed = answer.lower() in ("y\n", "yes\n") if action == "restart" else answer == name + "\n"
    if not is_confirmed:
        raise SystemExit("sbx: cancelled")


def network_diff(running: dict, fresh: dict) -> str:
    def lines(settings: dict | None, *, show_empty: bool = False) -> list[str]:
        if settings is None:
            return ["No configured network settings\n"]
        result = []
        for direction in ("forward", "reverse"):
            if show_empty and settings.get(direction) == []:
                result.append(f"{direction.capitalize()} TCP (empty)\n")
            for port in settings.get(direction, []):
                result.append(f"{direction.capitalize()} TCP {port}\n")
        if "default" in settings:
            result.append(f"Outbound default: {settings['default']}\n")
        if show_empty and settings.get("rules") == []:
            result.append("Outbound rules: (empty)\n")
        for rule in settings.get("rules", []):
            (action, address), = rule.items()
            result.append(f"Outbound: {action} {address}\n")
        return result

    diff = list(unified_diff(lines(running["effective"]), lines(fresh["effective"]), "running", "after restart"))
    if not diff:
        diff.append("Effective settings are unchanged.\n")
    if any(snapshot["source"] != snapshot["effective"] for snapshot in (running, fresh)):
        diff.extend(unified_diff(lines(running["source"]), lines(fresh["source"]),
                                 "configured at start", "configured now"))
    diff.extend(unified_diff(lines(running.get("project", {}), show_empty=True),
                             lines(fresh.get("project", {}), show_empty=True),
                             ".sbx/config.yaml at start", ".sbx/config.yaml now"))
    return "".join(diff)


def mount_diff(
    running: Instance, shares: Shares, replacements: tuple[ShareGrant, ...], *, agent_changed: bool,
) -> str:
    def describe(mount: BindMount) -> str:
        mode = "read-write" if mount.is_writable else "read-only"
        kind = "project history" if mount.kind == "transcripts" else mount.kind
        return (f"Mac {kind} ({mode}): {json.dumps(mount.source)} "
                f"-> guest {json.dumps(mount.destination)}\n")

    removed = (mount for mount in running.mounts if mount not in shares.mounts)
    added = (mount for mount in shares.mounts if mount not in running.mounts)
    changes = "".join("-" + describe(mount) for mount in removed) + "".join("+" + describe(mount) for mount in added)
    if shares.pending_history:
        changes += "+" + describe(shares.pending_history)
    for grant in replacements:
        changes += (f"Replaced Mac source or route: {json.dumps(grant.mount.source)} "
                    f"-> guest {json.dumps(grant.mount.destination)}.\n")
    if agent_changed:
        changes += "Replaced SSH agent socket.\n"
    if running.forward_agent != shares.forward_agent:
        changes += ("+SSH agent forwarding: guest processes can request signatures with your keys.\n"
                    if shares.forward_agent else "-SSH agent forwarding\n")
    return changes


def should_restart(record: dict, fresh: dict, access: str, changes: str, *, can_continue: bool) -> bool:
    name = record["instance"]["id"]
    subject = "Sandbox" if changes else "Network"
    if changes:
        changes = "Host access (- running, + after restart):\n" + changes
    options = "2. Continue with current settings\n" if can_continue else ""
    if not can_continue:
        changes += "Joining is unavailable because current host access changed.\n"
    network = network_diff(record["network"], fresh) if record["network"] != fresh else ""
    prompt = (
        f"{subject} settings changed for {name}. Active sessions: {len(record['sessions'])}.\n"
        "Current access remains in effect until the VM stops.\n"
        f"{changes}{network}"
        f"1. Restart sandbox and apply changes\n{options}3. Cancel\nChoice [3]: "
    )
    choice = read_confirmation(prompt)
    if choice == "2\n" and can_continue:
        return False
    if choice != "1\n":
        raise SystemExit("sbx: cancelled")
    confirm(record, "running", "restart", access=access)
    return True


def manage(container: Path, action: str, requested: str) -> int:
    with state_lock("startup") as state:
        name = resolve_id(state, requested)
        index = read_state(state, name)
    if not index or not re.fullmatch(r"project-[0-9a-f]{64}", str(index.get("key"))):
        raise SystemExit(f"sbx: unknown persistent ID {name}")
    key = index["key"]

    @contextmanager
    def target():
        with ExitStack() as locks:
            state = locks.enter_context(state_lock(key))
            record = read_project(state, key)
            if not record or record["instance"]["id"] != name or record["instance"]["token"] != index.get("token"):
                raise SystemExit(f"sbx: stale persistent ID {name}")
            operation = record["intent"] and record["intent"]["operation"]
            if operation == "provision" or (operation and action != "recover" and not (
                operation == "remove" and action == "rm"
            )):
                raise SystemExit(f"sbx: unresolved {operation} for {name}")
            fd = None
            if operation == "remove" and get_entry_info(name + ".ext4", dir_fd=state) is None:
                require_idle_project(container, record)
                status = "removed"
            else:
                fd = locks.enter_context(lock_disk(state, record))
                status = inspect(container, record)
            sessions = record["sessions"]
            if action == "recover":
                # Status alone cannot rule out a request still in flight. Only reconcile its observed effect.
                completed = {"create": "stopped", "start": "running", "stop": "stopped", "delete": None}
                if operation and operation != "admit" and (operation not in completed or completed[operation] != status):
                    raise SystemExit(f"sbx: unresolved {operation} for {name}")
                for nonce in sessions:
                    # VM retirement removes session leases only after verifying deletion and detachment.
                    if operation == "delete" and get_entry_info(nonce + ".lease", dir_fd=state) is None:
                        continue
                    if is_live(state, nonce):
                        raise SystemExit(f"sbx: active sessions on {name}")
                if not operation and not sessions and (not record["run_id"] or status == "running"):
                    raise SystemExit(f"sbx: no recoverable sessions on {name}")
            elif sessions:
                if action == "rm" or status != "running" or not all(is_live(state, peer) for peer in sessions):
                    raise SystemExit(f"sbx: active or uncertain sessions on {name}")
                if action == "stop":
                    raise SystemExit(f"sbx: active sessions on {name}; exit them normally or use sbx stop {name} --force")
            if action == "rm" and record["run_id"]:
                raise SystemExit(f"sbx: stop {name} before removing it")
            if requested != name and resolve_id(state, requested) != name:
                raise SystemExit(f"sbx: stale persistent ID {name}")
            check_record(state, key, record)
            yield state, record, status, fd

    with target() as (state, record, status, _):
        if action in ("force", "stop") and not record["run_id"]:
            return 0
        if action == "stop":
            if status != "running":
                raise SystemExit(f"sbx: unexpected VM state; check sbx stop --recover {name}")
            stop_running(container, state, key, record)
            return 0
    confirm(record, status or "absent", action)
    with target() as (state, current, observed, fd):
        if (current, observed) != (record, status):
            raise SystemExit(f"sbx: sandbox changed during confirmation: {name}")
        if action == "rm":
            with Lifecycle("Removing") as progress:
                progress.operation(f"Sandbox  {record['instance']['project']['image']}", "Removing", "Removed")
                if fd is not None:
                    begin(state, key, record, "remove")
                    inspect(container, record)
                    check_record(state, key, record)
                    check_disk_entry(state, get_disk(record), fd)
                    os.unlink(name + ".ext4", dir_fd=state)
                    os.fsync(state)
                write_state(state, name, {**index, "removed": True})
                os.unlink(key + ".json", dir_fd=state)
                os.fsync(state)
        elif status == "running":
            stop_running(container, state, key, record, recover=action == "recover")
        else:
            retire(container, state, key, record, expected=status)
    return 0


def stop_running(
    container: Path, state: int, key: str, record: dict, *, recover: bool = False,
    before_stop: Callable[[], object] | None = None,
) -> None:
    """Caller holds the project and disk locks and has revalidated the confirmed running snapshot."""
    name = record["instance"]["id"]
    sessions = record["sessions"]
    if sessions:
        # A launcher can exit while we wait for the guest to prove delivery of every exec.
        verify_started(container, record["run_id"], sessions)
        if read_project(state, key) != record or inspect(container, record) != "running":
            raise SystemExit(f"sbx: sandbox changed while checking sessions: {name}")
    if not recover and not all(is_live(state, peer) for peer in sessions):
        raise SystemExit(f"sbx: uncertain session on {name}")
    with Lifecycle("Stopping") as progress:
        progress.operation(f"Sandbox  {record['instance']['project']['image']}", "Stopping", "Stopped")
        retire(container, state, key, record, before_stop=before_stop)


def begin(state: int, key: str, record: dict, operation: str) -> None:
    record["intent"] = {"operation": operation, "id": uuid4().hex}
    save_project(state, key, record)


def all_grants(shares: Shares) -> tuple[ShareGrant, ...]:
    count = len(shares.mounts) - len(shares.additional_sources)
    builtins = tuple(
        ShareGrant(mount.source if mount.kind == "transcripts" else mount.destination.replace("/home/sandbox/", "~/", 1),
                   mount, root, hops)
        for mount, root, hops in zip(shares.mounts[:count], shares.mount_ids[:count], shares.builtin_hops, strict=True)
    )
    return builtins + shares.additional


def running_subset(shares: Shares, destinations: set[str], forward_agent: bool) -> Shares:
    """Select candidate shares by running mount target for later grant and identity checks."""
    current = [grant for grant in all_grants(shares) if grant.mount.destination in destinations]
    return Shares(
        tuple(grant.mount for grant in current), tuple(grant.identity for grant in current),
        shares.agent if forward_agent else None,
        additional_sources=tuple(grant.source for grant in current if grant.mount.is_additional),
        additional_hops=tuple(grant.hops for grant in current if grant.mount.is_additional),
        builtin_hops=tuple(grant.hops for grant in current if not grant.mount.is_additional),
        mac_grants=tuple(grant for grant in shares.mac_grants if grant.mount.destination in destinations),
    )


def source_identities(shares: Shares) -> dict[str, str]:
    # Modes are run settings. Retain physical grants across omissions and moves to a different target.
    accepted = {}
    for grant in all_grants(shares):
        identity = fingerprint({"source": grant.source, "resolved": grant.mount.source,
                                "root": grant.identity, "hops": grant.hops})
        accepted[grant.mount.destination] = accepted["source:" + grant.source] = identity
    if shares.agent:
        accepted["agent"] = fingerprint({"agent": shares.agent})
    return accepted


def replacement_grants(accepted: dict, shares: Shares) -> tuple[ShareGrant, ...]:
    current = source_identities(shares)
    return tuple(grant for grant in all_grants(shares) if any(
        key in accepted and current[key] != accepted[key] for key in (grant.mount.destination, "source:" + grant.source)
    ))


def share_record(shares: Shares) -> dict:
    if not shares.mounts and not shares.forward_agent:
        return {}
    builtin_count = len(shares.mounts) - len(shares.additional_sources)
    record = {
        # Built-in access is fixed by kind; only additional mounts specify an access mode.
        "mounts": [{key: value for key, value in asdict(mount).items() if value is not None}
                   for mount in shares.mounts],
        "forward_agent": shares.forward_agent,
        "identity": fingerprint({"mounts": shares.mount_ids[:builtin_count], "hops": shares.builtin_hops,
                                 "agent": shares.agent}),
    }
    if shares.additional_sources:
        record["additional"] = [
            {"source": grant.source, "identity": list(grant.identity), "hops": list(map(list, grant.hops))}
            for grant in shares.additional
        ]
    return record


def share_approvals(run_id: str, grants: tuple[ShareGrant, ...]) -> dict[str, str]:
    return {grant.mount.destination: fingerprint({"run": run_id, "grant": asdict(grant)}) for grant in grants}


def make_instance(record: dict) -> Instance:
    instance = record["instance"]
    project = instance["project"]
    shares = record["shares"]
    owner = {key: record[key] for key in ("instance", "disk", "run_id", "shares")}
    return Instance(record["run_id"], fingerprint(owner), Path(project["workspace"]), instance["generation"],
                    fingerprint(project), mounts=tuple(BindMount(**mount) for mount in shares.get("mounts", ())),
                    forward_agent=shares.get("forward_agent", False))


def get_disk(record: dict) -> Disk:
    return Disk(record["instance"]["id"], **record["disk"])


def check_disk_entry(state: int, disk: Disk, fd: int) -> None:
    disk.verify_file()
    check_private_file(fd)
    opened = os.fstat(fd)
    entry = os.stat(disk.sandbox + ".ext4", dir_fd=state, follow_symlinks=False)
    if not os.path.samestat(opened, entry) or (opened.st_dev, opened.st_ino) != (disk.device, disk.inode):
        raise SystemExit(f"sbx: disk changed for {disk.sandbox}")


@contextmanager
def lock_disk(state: int, record: dict) -> Iterator[int]:
    if not record["run_id"] and "last_run" in record:
        check_stopped_gateway(state, record["last_run"])
    disk = get_disk(record)
    disk.verify_file()
    # Apple Container needs exclusive access to the block file during boot.
    with state_lock(f"disk-{disk.device}-{disk.inode}", wait=False) as directory:
        if not os.path.samestat(os.fstat(state), os.fstat(directory)):
            raise SystemExit("sbx: sandbox state directory changed")
        fd = os.open(disk.sandbox + ".ext4", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state)
        try:
            check_disk_entry(state, disk, fd)
            yield fd
        finally:
            os.close(fd)


def require_idle_project(container: Path, record: dict) -> None:
    instance = record["instance"]
    active_peers(container, instance["id"], fingerprint(instance["project"]), creating=True)


def inspect(container: Path, record: dict, *, for_launch: bool = False) -> str | None:
    disk = get_disk(record)
    if record["run_id"]:
        return disk.inspect(container, make_instance(record), for_launch=for_launch)
    disk.require_detached()
    require_idle_project(container, record)
    return "stopped"


def check_record(state: int, key: str, record: dict) -> None:
    if read_project(state, key) != record:
        raise SystemExit(f"sbx: sandbox changed during admission: {record['instance']['id']}")


def retire(
    container: Path, state: int, key: str, record: dict, *, expected: str | None = "running",
    before_stop: Callable[[], object] | None = None,
) -> None:
    run = record["run_id"]
    check_record(state, key, record)
    status = inspect(container, record)
    if status != expected:
        raise SystemExit(f"sbx: VM changed before stopping {run}")
    if before_stop:
        before_stop()
    check_record(state, key, record)
    if status == "running":
        begin(state, key, record, "stop")
        run_transition(container, "stop", run)
        status = inspect(container, record)
        if status != "stopped":
            raise SystemExit(f"sbx: cannot confirm stop for {run}")
    release_gateway(state, run)
    if status == "stopped":
        check_record(state, key, record)
        if inspect(container, record) != "stopped":
            raise SystemExit(f"sbx: cannot confirm stop for {run}")
        check_record(state, key, record)
        begin(state, key, record, "delete")
        run_transition(container, "delete", run)
        if inspect(container, record) is not None:
            raise SystemExit(f"sbx: cannot confirm deletion of {run}")
    get_disk(record).require_detached()
    check_record(state, key, record)
    for nonce in record["sessions"]:
        with suppress(FileNotFoundError):
            os.unlink(nonce + ".lease", dir_fd=state)
    record.update(last_run=run, run_id=None, sessions=[], intent=None)
    for field in ("network", "shares", "share_approvals"):
        record.pop(field, None)
    save_project(state, key, record)


def stale_trust(instance: dict) -> SystemExit:
    problem = f"stale trust on {instance['id']}"
    return DiagnosticError(
        f"{problem}; review host CAs and recreate the sandbox",
        terminal=f"{problem}: host CAs changed or cannot be verified. Check macOS trust settings and trust_host_cas.",
    )


def list_projects(container: Path) -> int:
    @cache
    def current_trust(workspace: Path, device: int, inode: int) -> str | None:
        try:
            identity = workspace.lstat()
            if (identity.st_dev, identity.st_ino) != (device, inode):
                return "unverified"
            defaults = merge_launch_defaults(load_defaults(), load_project_defaults(workspace, identity))
            roots = get_host_cas(defaults, use_config=True)
        except (OSError, ValueError):
            return "unverified"
        return roots.fingerprint if roots is not None else None

    is_terminal = sys.stdout.isatty()
    rows = []
    colors = PROJECT_COLORS.copy()
    with state_lock("startup") as state:
        keys = sorted(path[:-5] for path in os.listdir(state) if path.startswith("project-") and path.endswith(".json"))
        reservations = group_reserved_ids(state) if is_terminal else {}
    result = 0
    for key in keys:
        with state_lock(key) as state:
            try:
                record = read_project(state, key)
            except (SystemExit, OSError) as error:
                if isinstance(error, SystemExit) and isinstance(error.code, int):
                    raise
                write_diagnostic(str(error))
                result = 1
                continue
            if record is None:
                continue
            instance = record["instance"]
            project = instance["project"]
            intent = record["intent"]
            status = "unresolved-" + intent["operation"] if intent else "unknown"
            count = "?" if is_terminal else "unknown"
            notices = []
            if project.get("use_config") and instance["trust"] != current_trust(
                Path(project["workspace"]), instance["device"], instance["inode"],
            ):
                notices.append("stale-trust")
            try:
                if not intent:
                    if get_entry_info(instance["id"] + ".ext4", dir_fd=state) is None:
                        status = "missing" if is_terminal else "unknown"
                        raise SystemExit(f"sbx: missing sandbox disk {instance['id']}")
                    with lock_disk(state, record):
                        status = inspect(container, record)
                    if status is None or (status == "stopped" and record["run_id"]):
                        status = "missing" if is_terminal else "unknown"
                        raise SystemExit(f"sbx: unexpected VM state; check sbx stop --recover {instance['id']}")
                    if all(is_live(state, nonce) for nonce in record["sessions"]):
                        count = str(len(record["sessions"]))
                base = instance.get("base", instance["generation"])
                if has_image_update(state, project["image"], base):
                    notices.append("update")
                elif "base" in instance and has_variant_update(
                    state, project["image"], base, instance["trust"], instance["generation"],
                ):
                    notices.append("update")
            except (SystemExit, OSError) as error:
                if isinstance(error, SystemExit) and isinstance(error.code, int):
                    raise
                write_diagnostic(str(error))
                result = 1
            if not is_terminal:
                print(instance["id"], project["image"], trust_mode(instance), project["access"],
                      status, count, json.dumps(project["workspace"]), *notices)
                continue
            if intent:
                colors[status] = "yellow"
            name = instance["id"]
            if (match := FULL_ID.fullmatch(name)) and reservations.get(match["short"]) == [name]:
                name = match["short"]
            rows.append((name, project["image"], trust_mode(instance), status, count,
                         display_workspace(project["workspace"]), " ".join(notices) or "-"))
    if is_terminal:
        headers = ("ID", "IMAGE", "TRUST", "STATE", "SESSIONS", "WORKSPACE")
        id_width = max((len(row[0]) for row in rows), default=12)
        state_width = max((len(row[3]) for row in rows), default=7)
        # ID, STATE and SESSIONS take five padding cells. Rich shrinks the other wide
        # columns evenly, so each needs room for the last column's longest word and its left pad.
        minimum_width = id_width + state_width + len("SESSIONS") + 5
        if any(row[-1] != "-" for row in rows):
            headers += ("NOTES",)
            minimum_width += 4 * (len("stale-trust") + 1)
        else:
            minimum_width += 3 * (len("WORKSPACE") + 1)
            rows = [row[:-1] for row in rows]
        print_table(headers, rows, right_align=("SESSIONS",), stack_below=minimum_width, status_colors=colors)
    return result


def project_identity(image: str, workspace: Path, use_config: bool) -> tuple[str, dict]:
    project = {"image": image, "workspace": str(workspace), "access": "rw", "use_config": use_config}
    return "project-" + fingerprint(project), project


def retained_instance(image: str, workspace: Path, use_config: bool) -> dict | None:
    key, _ = project_identity(image, workspace, use_config)
    try:
        if not (get_private_root() / "state" / f"{key}.json").is_file():
            return None
        with state_lock(key) as state:
            record = read_project(state, key)
            return record["instance"] if record else None
    except OSError as error:
        raise SystemExit(f"sbx: cannot check retained disk: {error}") from None


def launch(
    container: Path, image: str, host_cas: HostCAs | None, identity: os.stat_result,
    checked_workspace: Callable[[], Path], request: NetworkRequest, policy: bytes | None, grants: tuple[ShareGrant, ...],
    *, guest_args: tuple[str, ...], defaults: dict, use_config: bool, checked_shares: Callable[[dict, bool], Shares],
) -> int:
    workspace = checked_workspace()
    runtime_executable()
    network = network_executable()
    fresh = request.snapshot()
    access = project_access(workspace, request.project_grants(), grants)
    snapshot = fresh
    key, project = project_identity(image, workspace, use_config)
    trust = host_cas.fingerprint if host_cas is not None else None
    terminal = read_terminal()
    nonce = uuid4().hex
    with ExitStack() as resources:
        locks = resources.enter_context(ExitStack())
        state = locks.enter_context(state_lock(key))
        record = read_project(state, key)
        if record is None:
            locks.close()
            if access:
                checked_workspace()
                confirm_project_start(access)
                checked_workspace()
            images = locks.enter_context(state_lock("images"))
            # A competing creator may have won while we waited. Keep its lock
            # for admission, but never hold a project lock through a build.
            lookup = locks.enter_context(ExitStack())
            state = lookup.enter_context(state_lock(key))
            record = read_project(state, key)
            if record is None:
                lookup.close()
                selection = resolve_generation(container, images, image, host_cas)
                if selection is None:
                    raise SystemExit(f"sbx: {missing_build(image, use_config)}")
                base, generation = selection
                state = locks.enter_context(state_lock(key))
                record = read_project(state, key)
            if access and record is not None:
                raise SystemExit("sbx: sandbox changed during confirmation; retry")
        if checked_workspace() != workspace:
            raise SystemExit("sbx: workspace path changed during setup")
        is_new = record is None
        if is_new:
            instance = {
                "id": "sbx-p-" + uuid4().hex, "token": uuid4().hex, "project": project,
                "device": identity.st_dev, "inode": identity.st_ino, "generation": generation, "trust": trust,
            }
            if host_cas and host_cas.certificates:
                instance["base"] = base
            record = {"instance": instance, "sessions": [], "run_id": None, "history": {}, "accepted": {}}
        else:
            instance = record["instance"]
            if (instance["project"] != project or instance["device"] != identity.st_dev
                    or instance["inode"] != identity.st_ino):
                raise SystemExit(f"sbx: workspace changed for {instance['id']}")
            if trust != instance["trust"]:
                raise stale_trust(instance)
            if record["intent"]:
                raise SystemExit(f"sbx: unresolved {record['intent']['operation']} for {instance['id']}")
            if not all(is_live(state, peer) for peer in record["sessions"]):
                raise SystemExit(f"sbx: uncertain session; check sbx stop --recover {instance['id']}")
            generation = instance["generation"]
            locks.enter_context(lock_disk(state, record))
        name = instance["id"]
        is_running = record["run_id"] is not None
        # Don't create a missing writable history directory before consent to a new run.
        shares = checked_shares(generation, is_new)

        def check_settings() -> None:
            if not has_current_host_cas(host_cas):
                raise stale_trust(instance)
            if checked_workspace() != workspace:
                raise SystemExit("sbx: workspace path changed during setup")
            if checked_shares(generation, is_new) != shares:
                raise SystemExit("sbx: host shares changed during admission; retry")

        def check_generation() -> None:
            if is_new:
                verify_created_generation(container, state, image, base, generation, host_cas)
            elif "base" in instance:
                verify_variant(container, image, instance["base"], generation)
            else:
                verify_generation(container, image, generation)

        def check_running() -> None:
            check_record(state, key, record)
            check_generation()
            if inspect(container, record, for_launch=True) != "running":
                raise SystemExit(f"sbx: unexpected stop for {name}; check sbx stop --recover {name}")
            run = record["run_id"]
            check_gateway(state, run, snapshot["effective"]["forward"])
            check_settings()
            check_record(state, key, record)
            if not all(is_live(state, peer) for peer in record["sessions"]):
                raise SystemExit(f"sbx: uncertain session; check sbx stop --recover {name}")

        def check_change() -> None:
            check_running()
            with admit_mounts(container, running, shares, action="join"):
                check_settings()
            if running.mounts or changes or is_restart:
                verify_session_mounts(container, running.name, running.mounts)
            check_running()

        is_restart = False
        accepted = record["accepted"]
        replacements = replacement_grants(accepted, shares) if accepted else ()
        agent_changed = (shares.forward_agent and "agent" in accepted
                         and source_identities(shares)["agent"] != accepted["agent"])
        history = shares.pending_history
        replaces_history = history is not None and history.destination in accepted
        replacing = bool(replacements) or agent_changed or replaces_history
        if replacing:
            access = ("Restarting also accepts the replacement sources for this disk.\n" if is_running else
                      f"Mac sources were replaced. sbx will keep guest disk {name}.\n")
            if replaces_history:
                access += (f"Create replacement project history at {json.dumps(history.source)} "
                           f"for {json.dumps(history.destination)}. The guest can read, change or delete it.\n")
            if agent_changed:
                access += (f"Replaced SSH agent at {json.dumps(shares.agent_socket)}: "
                           "guest processes can request signatures with your keys.\n")
            access += project_access(workspace, request.project_grants(), grants, replacements=replacements)
        if not is_new and not is_running and access:
            inspect(container, record)
            check_settings()
            locks.close()
            confirm_project_start(access, replacing=replacing)
            state = locks.enter_context(state_lock(key))
            locks.enter_context(lock_disk(state, record))
            check_record(state, key, record)
            check_settings()
        if is_running:
            snapshot = record.get("network")
            if not is_network_snapshot(snapshot):
                raise SystemExit(f"sbx: cannot verify network settings for {name}; close all sessions and retry")
            running = make_instance(record)
            destinations = {mount.destination for mount in running.mounts}
            current = running_subset(shares, destinations, running.forward_agent)
            can_continue = share_record(current) == record["shares"]
            changes = mount_diff(running, shares, replacements, agent_changed=agent_changed)
            has_mount_changes = share_record(shares) != record["shares"] or history is not None
            if has_mount_changes and not changes:
                raise SystemExit(f"sbx: cannot verify host shares on {name}; close all sessions and retry")
            for target, approval in share_approvals(running.name, grants).items():
                if target in destinations and record.get("share_approvals", {}).get(target) != approval:
                    can_continue = False
                    changes += f"Project share approval required for {json.dumps(target)}.\n"
        if is_running and (changes or request.snapshot(snapshot) != snapshot):
            if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
                reason = "network policy changed for"
                if changes:
                    reason = "stale shares on" if has_mount_changes else "cannot verify share approval for"
                raise SystemExit(f"sbx: {reason} {name}; retry in a terminal or close all sessions to stop the VM, "
                                 "then reopen to review")
            check_change()
            locks.close()
            is_restart = should_restart(record, fresh, access, changes, can_continue=can_continue)
            state = locks.enter_context(state_lock(key))
            locks.enter_context(lock_disk(state, record))
            check_change()
        if history and (not is_running or is_restart):
            prepared = checked_shares(generation, True)
            if (prepared.agent != shares.agent or history not in prepared.mounts
                    or tuple(g for g in all_grants(prepared) if g.mount.kind != "transcripts") != all_grants(shares)):
                raise SystemExit("sbx: host shares changed during approval; review the changes and retry")
            shares = prepared
        if is_restart:
            stop_running(container, state, key, record, before_stop=check_change)
            is_running = False
            snapshot = fresh

        def report_restart_failure() -> None:
            if is_restart:
                write_diagnostic(f"sbx: previous sessions ended, but restart of {name} was not confirmed. "
                                 "sbx kept the guest disk. Check sbx ls before retrying.", is_warning=True)

        def register_session() -> None:
            resources.enter_context(open_lease(state, nonce))
            record["sessions"].append(nonce)
            try:
                save_project(state, key, record)
            except (OSError, SystemExit):
                committed = read_project(state, key)
                if committed is None or nonce not in committed["sessions"]:
                    os.unlink(nonce + ".lease", dir_fd=state)
                raise

        try:
            sandbox = f"Sandbox  {image}"
            effective = snapshot["effective"]
            ports = effective["forward"]
            progress = locks.enter_context(Lifecycle("Running", has_ports=bool(ports), reverse=effective["reverse"]))
            if is_running:
                progress.operation(sandbox, "Reusing", "Reused")
                check_running()
                with admit_mounts(container, running, current, action="join"):
                    check_settings()
                register_session()
            else:
                check_generation()
                candidate = {**record, "run_id": "sbx-r-" + uuid4().hex, "shares": share_record(shares),
                             "network": snapshot}
                if is_new:
                    progress.operation(sandbox, "Creating", "Created")
                    plan = Instance(candidate["run_id"], "", workspace, generation, fingerprint(project),
                                    shares.mounts, shares.forward_agent)
                    verify_share_image(container, image, plan)
                    with admit_mounts(container, plan, shares, action="create"):
                        check_settings()
                        reject_orphan(state, key)
                        reserve_id(state, key, instance)
                        begin(state, key, record, "provision")
                        try:
                            disk = provision(name, generation)
                        except ProvisionRejected:
                            check_record(state, key, record)
                            if get_entry_info(name + ".ext4", dir_fd=state) is None:
                                write_state(state, name, {"key": key, "token": instance["token"], "removed": True})
                                os.unlink(key + ".json", dir_fd=state)
                                os.fsync(state)
                            raise
                        check_record(state, key, record)
                        record.update(disk=disk.identity, intent=None)
                        save_project(state, key, record)
                        locks.enter_context(lock_disk(state, record))
                        candidate["disk"] = disk.identity
                else:
                    progress.operation(sandbox, "Starting", "Started")
                    inspect(container, record)
                    verify_retained_targets(get_disk(record), make_instance(candidate), record["history"])
                runtime = make_instance(candidate)
                with admit_mounts(container, runtime, shares, action="create"):
                    check_generation()
                    get_disk(record).require_detached()
                    check_settings()
                    check_record(state, key, record)
                    record = candidate
                    begin(state, key, record, "create")
                    get_disk(record).create(container, runtime)
                if is_new:
                    progress.operation(sandbox, "Starting", "Started")
                try:
                    with admit_mounts(container, runtime, shares, action="start"):
                        check_generation()
                        if inspect(container, record, for_launch=True) != "stopped":
                            raise SystemExit(f"sbx: expected a stopped container for {name}")
                        check_settings()
                        check_record(state, key, record)
                        begin(state, key, record, "start")
                        run_transition(container, "start", runtime.name, agent_socket=shares.agent_socket)
                        if inspect(container, record) != "running":
                            raise SystemExit(f"sbx: cannot confirm start for {name}")
                        check_record(state, key, record)
                        begin(state, key, record, "admit")
                    if inspect(container, record, for_launch=True) != "running":
                        raise SystemExit(f"sbx: unexpected stop for {name}")
                    check_settings()
                    if shares.forward_agent:
                        runtime.prepare_ssh_agent(container)
                    progress.operation("Network  gateway", "Starting", "Ready")
                    start_gateway(network, container, state, runtime.name, policy, ports)
                except (SystemExit, OSError):
                    if record["intent"]["operation"] != "start":
                        expected = "stopped" if record["intent"]["operation"] == "create" else "running"
                        retire(container, state, key, record, expected=expected)
                    raise
        except (OSError, SystemExit):
            report_restart_failure()
            raise
        run = record["run_id"]
        try:
            check_running()
            verify_session_mounts(container, run, current.mounts if is_running else shares.mounts)
            check_running()
            reports = resources.enter_context(ExitStack())
            if ports:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                lease = os.open(f"forward-{run}.lease", flags, dir_fd=state)
                reports.callback(os.close, lease)
                check_private_file(lease)
                reports.enter_context(report_conflicts(lease, ports))
            if not is_running:
                record["intent"] = None
                record["history"].update(target_kinds(runtime))
                record["accepted"].update(source_identities(shares))
                if grants:
                    record["share_approvals"] = share_approvals(run, grants)
                register_session()
        except (SystemExit, OSError):
            progress.has_failed = True
            report_restart_failure()
            if is_running:
                locks.close()
                finish(container, key, instance, run, nonce)
            else:
                retire(container, state, key, record)
            raise
        locks.close()

        def active_session(state: int) -> dict | None:
            current = read_project(state, key)
            if current and current["run_id"] == run and not current["intent"] and nonce in current["sessions"]:
                return current
            return None

        @contextmanager
        def receipt_lock() -> Iterator[None]:
            with state_lock(key) as state:
                current = active_session(state)
                if current is None:
                    raise SystemExit(f"sbx: session ended before reading the exit status for {name}")
                with lock_disk(state, current):
                    if inspect(container, current) != "running":
                        raise SystemExit(f"sbx: session ended before reading the exit status for {name}")
                    check_record(state, key, current)
                    yield

        try:
            with reports:
                if ports:
                    progress.monitoring(ports)
                status = run_guest(
                    container, {"id": run, "generation": generation}, nonce, terminal, guest_args=guest_args,
                    environment=defaults.get("env"), git_user=defaults["git_user"], receipt_lock=receipt_lock(),
                )
        except ClientNotStarted:
            finish(container, key, instance, run, nonce)
            raise
        except (SystemExit, OSError):
            try:
                with state_lock(key) as state:
                    if active_session(state):
                        warning = f"sbx: uncertain session; check sbx stop --recover {instance['id']}"
                        write_diagnostic(warning, is_warning=True)
            except (SystemExit, OSError) as error:
                write_diagnostic(f"sbx: cannot check session for {instance['id']}: {error}", is_warning=True)
            raise
        try:
            finish(container, key, instance, run, nonce, has_receipt=True)
        except (SystemExit, OSError) as error:
            write_diagnostic(f"sbx: cleanup failed for {instance['id']}: {error}", is_warning=True)
            return status or (error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1)
        return status


def finish(container: Path, key: str, instance: dict, run: str, nonce: str, *, has_receipt: bool = False) -> None:
    with state_lock(key) as state, ExitStack() as locks:
        record = read_project(state, key)
        if not record or nonce not in record["sessions"]:
            # A confirmed stop can retire both the session and its lease after the receipt read.
            try:
                os.stat(nonce + ".lease", dir_fd=state, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise SystemExit(f"sbx: session record changed for {instance['id']}")
        if record["instance"] != instance or record["run_id"] != run or record["intent"]:
            raise SystemExit(f"sbx: session record changed for {instance['id']}")
        locks.enter_context(lock_disk(state, record))
        record["sessions"].remove(nonce)
        try:
            if inspect(container, record) != "running":
                raise SystemExit(f"sbx: unexpected stop for {instance['id']}")
        except (OSError, SystemExit):
            if not has_receipt:
                # No guest command was sent. Release our lease without acting on an unverified VM.
                save_project(state, key, record)
                os.unlink(nonce + ".lease", dir_fd=state)
            raise
        remaining = len(record["sessions"])
        sandbox = f"Sandbox  {instance['project']['image']}"
        with Lifecycle("Detaching" if remaining else "Stopping") as progress:
            if has_receipt:
                progress.resume()
            if remaining:
                if has_receipt:
                    noun = "session" if remaining == 1 else "sessions"
                    progress.operation(sandbox, "Detaching", f"Detached ({remaining} {noun} remaining)")
                save_project(state, key, record)
            else:
                progress.operation(sandbox, "Stopping", "Stopped")
                begin(state, key, record, "stop")
            try:
                os.unlink(nonce + ".lease", dir_fd=state)
                if has_receipt:
                    remove_receipt(container, run, nonce)
            finally:
                if not remaining:
                    retire(container, state, key, record)
