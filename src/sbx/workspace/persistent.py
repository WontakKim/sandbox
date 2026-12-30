from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass
from difflib import unified_diff
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

from ..diagnostics import (
    DiagnosticError, format_diagnostic, is_terminal as is_terminal_stream, write_diagnostic, write_stderr,
)
from ..host_cas import HostCAs, has_current_host_cas
from ..image.definitions import Definition, workspace_image_name
from ..image.generations import verify_generation
from ..image.selection import missing_build, resolve_generation
from ..image.trust import variant_key, verify_variant
from ..progress import Lifecycle
from ..runtime import ownership
from ..runtime.container import BindMount, Instance, active_peers, container_executable
from ..runtime.disk import Disk, ProvisionRejected, is_generation, runtime_executable
from ..runtime.network import network_executable, start_network
from ..runtime.process import prepare_command, read_terminal, restore_terminal
from ..runtime.workspace import (
    NotSubmitted, Uncertain, Workspace, _parent, _token, _valid_identity, _valid_stamp, provision, require_detached,
)
from ..settings import BUILTIN_IMAGES, NetworkRequest, is_network_snapshot, validate_user_name
from ..state import check_private_file, get_entry_info, get_private_root, read_state, state_lock, write_state
from ..terminal import escape_controls, print_table
from ..version import get_version, is_version
from .admission import admit_mounts
from .publish import report_conflicts, start_monitor
from .shares import ShareGrant, Shares
from .targets import target_kinds
from .verification import verify_created_generation, verify_image_runtime, verify_guest_mounts, verify_share_image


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
        raise SystemExit(f"sbx: port monitor unavailable for {name}; close all Processes and retry")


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


RUN_FIELDS = ("runtime_version", "network", "shares", "share_approvals", "use_config", "phase", "tools")
GUEST_MUTATIONS = ("bootstrap", "ensure", "prepare", "release", "retire", "shutdown")


def check_intent(record: dict) -> None:
    intent = record["intent"]
    if intent is None:
        return
    operation = intent["operation"]
    fields = {"operation", "id"}
    tasks = record["tasks"]
    owners = record["processes"]
    if not isinstance(operation, str) or not _token(intent["id"]):
        raise ValueError
    if operation == "ensure":
        fields.update(("slot", "container", "shares", "targets"))
        if (not _token(intent["container"]) or intent["container"] in tasks
                or record["slots"][intent["slot"]]["use_config"] != record["use_config"]
                or any(task["slot"] == intent["slot"] for task in tasks.values())
                or not isinstance(intent["shares"], dict) or not isinstance(intent["targets"], dict)):
            raise ValueError
    elif operation in ("prepare", "release"):
        fields.update(("container", "process"))
        owner = owners[intent["process"]]
        if owner["container"] != intent["container"] or "stamp" in owner or "clean" in owner:
            raise ValueError
    elif operation == "retire":
        fields.add("container")
        if intent["container"] not in tasks or any(o["container"] == intent["container"] for o in owners.values()):
            raise ValueError
    elif tasks or owners:
        raise ValueError
    if operation in GUEST_MUTATIONS and intent.get("failed") is True:
        fields.add("failed")
    if intent.keys() != fields:
        raise ValueError


def read_project(state: int, key: str) -> dict | None:
    record = read_state(state, key)
    if record is None:
        return None
    if record.pop("checksum", None) != fingerprint({key: record}):
        raise SystemExit(f"sbx: corrupt sandbox state for {key}")
    try:
        instance = record["instance"]
        name = instance["id"]
        project = instance["project"]
        run = record["run_id"]
        intent = record["intent"]
        operation = None if intent is None else intent["operation"]
        if (not FULL_ID.fullmatch(name) or not _token(instance["token"])
                or instance.keys() != {"id", "token", "project", "device", "inode", "generation"}
                or not Path(project["workspace"]).is_absolute()
                or project_identity(Path(project["workspace"])) != (key, project)
                or not all(type(instance[field]) is int for field in ("device", "inode"))
                or not is_generation(instance["generation"]) or not isinstance(record["accepted"], dict)
                or not _valid_identity(instance["generation"]["identity"])
                or not re.fullmatch(r"sbx/ubuntu:[0-9a-f]{32}", instance["generation"]["stage"])
                or instance["generation"]["identity"]["command"] != ["/bin/bash"]
                or not isinstance(record.get("share_approvals", {}), dict)
                or not isinstance(record["slots"], dict) or not isinstance(record["tasks"], dict)
                or not isinstance(record["processes"], dict)):
            raise ValueError
        check_intent(record)
        fields = {"instance", "disk", "slots", "tasks", "processes", "accepted", "run_id", "intent", "last_run"}
        if "last_run" in record and not re.fullmatch(r"sbx-r-[0-9a-f]{32}", record["last_run"]):
            raise ValueError
        if run is None:
            if record["tasks"] or record["processes"] or operation not in (None, "provision", "remove"):
                raise ValueError
        else:
            fields.update(RUN_FIELDS)
            if "runtime_version" in record and not is_version(record["runtime_version"]):
                raise ValueError
            if (not re.fullmatch(r"sbx-r-[0-9a-f]{32}", run) or type(record["use_config"]) is not bool
                    or not isinstance(record["tools"], list) or not all(isinstance(tool, str) for tool in record["tools"])
                    or record["phase"] not in ("starting", "ready", "draining", "stopping")
                    or operation not in (None, "create", "start", "admit", "stop", "delete", *GUEST_MUTATIONS)):
                raise ValueError
            make_instance(record)
        if record.keys() - fields:
            raise ValueError
        if operation != "provision":
            disk = get_disk(record)
            if type(disk.device) is not int or type(disk.inode) is not int:
                raise ValueError
        logical = set()
        for slot, data in record["slots"].items():
            pair = (data["image"], data["use_config"])
            if pair[0] == workspace_image_name(Path(project["workspace"]), instance["device"], instance["inode"]):
                if not pair[1]:
                    raise ValueError
            elif pair[0] not in BUILTIN_IMAGES:
                validate_user_name(pair[0])
            if (not _token(slot) or pair in logical or not isinstance(pair[0], str) or type(pair[1]) is not bool
                    or data.keys() - {"image", "use_config", "generation", "trust", "base", "history", "parent"}
                    or not is_generation(data["generation"]) or not _valid_identity(data["generation"]["identity"])
                    or ("parent" in data and data["parent"] != _parent(data["generation"]["identity"]))
                    or (data["trust"] is not None and not re.fullmatch(r"[0-9a-f]{64}", data["trust"]))
                    or (not data["use_config"] and data["trust"] is not None)
                    or any(not path.startswith("/") or kind not in ("file", "directory")
                           for path, kind in data["history"].items())):
                raise ValueError
            base = data.get("base", data["generation"])
            if (not is_generation(base) or not _valid_identity(base["identity"])
                    or not re.fullmatch(rf"sbx/{data['image']}:[0-9a-f]{{32}}", base["stage"])):
                raise ValueError
            if "base" in data:
                variant = variant_key(data["image"], base, data["trust"])
                if not re.fullmatch(rf"sbx/sbx-trust:{variant}-[0-9a-f]{{32}}", data["generation"]["stage"]):
                    raise ValueError
            logical.add(pair)
        active = set()
        for task, data in record["tasks"].items():
            slot = data["slot"]
            if (not _token(task) or slot in active or record["slots"][slot]["use_config"] != record["use_config"]
                    or data.keys() != {"slot", "parent", "pid", "start", "shares"} or not _valid_stamp(data)
                    or data["parent"] != record["slots"][slot]["parent"] or not isinstance(data["shares"], dict)):
                raise ValueError
            active.add(slot)
        for process, owner in record["processes"].items():
            proof = owner["proof"]
            if (not _token(process) or owner["container"] not in record["tasks"]
                    or owner.keys() - {"container", "proof", "stamp", "clean", "exit"}
                    or ("stamp" in owner and not _valid_stamp(owner["stamp"]))
                    or ("clean" in owner and not _token(owner["clean"]))
                    or proof.keys() != {"device", "inode", "token", "terminal"}
                    or not all(type(proof[field]) is int for field in ("device", "inode"))
                    or not re.fullmatch(r"[0-9a-f]{64}", proof["token"]) or not isinstance(proof["terminal"], str)):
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
    "stale": "yellow", "update": "yellow", "stale-trust": "red",
}


def display_workspace(value: str) -> str:
    workspace = Path(value)
    home = Path.home()
    return str(Path("~") / workspace.relative_to(home)) if workspace.is_relative_to(home) else value


def trust_mode(slot: dict) -> str:
    if not slot["use_config"]:
        return "bare"
    return "host" if slot["trust"] is not None else "off"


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


def confirm(record: dict, status: str, action: str, *, access: str = "", removal_id: str = "") -> None:
    instance = record["instance"]
    name = removal_id or instance["id"]
    if not is_terminal_stream(sys.stdin):
        if action == "recover" and record["intent"]:
            operation = record["intent"]["operation"]
            raise SystemExit(f"sbx: recovery after interrupted {operation} on {name} requires a terminal")
        raise SystemExit(f"sbx: confirmation for {name} requires a terminal")
    if sys.stderr is None or sys.stderr.closed:
        raise SystemExit(f"sbx: cannot display confirmation for {name}")
    if sys.stderr.isatty():
        project = instance["project"]
        rows = [(name, slot["image"], trust_mode(slot), status, display_workspace(project["workspace"]))
                for slot in record["slots"].values()]
        # Allow 24 columns for the workspace alongside a full ID and the standard labels.
        print_table(("ID", "IMAGE", "TRUST", "STATE", "WORKSPACE"), rows,
                    status_colors=PROJECT_COLORS, stack_below=90, stderr=True)
        if action in ("force", "restart"):
            warning = (
                f"Active Processes: {len(record['processes'])}. Stopping will end all Processes and their "
                "descendants, including background processes. "
                "You may lose unsaved work. sbx will keep the guest disk."
            )
            if action == "restart":
                warning += (" A successful restart opens one new Process with the new settings. "
                            "Checks can fail after stopping the VM. Previous Processes won't be restored.")
        elif action == "recover" and status != "running":
            warning = (
                f"Recorded Processes: {len(record['processes'])}. The VM is {status}. "
                "Clearing stale run state cannot restore unsaved work. sbx will keep the guest disk."
            )
        elif action == "recover":
            warning = (
                f"Recorded Processes: {len(record['processes'])}. Stopping the entire VM will end all Processes "
                "and their descendants and may kill unseen jobs. You may lose unsaved work. sbx will keep the guest disk."
            )
        else:
            warning = ("This permanently deletes the guest disk and all Snapshots for every Image in both "
                       "config modes, not the host workspace.")
        warning = format_diagnostic(warning, is_warning=True) + "\n"
    elif action != "rm":
        raise SystemExit(f"sbx: confirmation for {name} requires stderr on a terminal")
    else:
        warning = "Permanently discard the guest disk. This removes all Snapshots in both config modes. "
    if action == "rm":
        question = f"Type {name} to confirm: "
    elif action == "restart":
        question = ("Restart sandbox and grant this access until the VM stops? [y/N] " if access else
                    "Restart sandbox and apply changes? [y/N] ")
    elif status == "running":
        question = "Stop the entire Workspace VM? [y/N] "
    else:
        question = "Clear stale Workspace run state? [y/N] "
    answer = read_confirmation(warning + access + question)
    is_confirmed = answer.lower() in ("y\n", "yes\n") if action != "rm" else answer == name + "\n"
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
        f"{subject} settings changed for {name}. Active Processes: {len(record['processes'])}.\n"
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
    owner = {key: record[key] for key in ("instance", "disk", "run_id", "shares", "use_config")}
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


def check_record(state: int, key: str, record: dict) -> None:
    if read_project(state, key) != record:
        raise SystemExit(f"sbx: sandbox changed during admission: {record['instance']['id']}")


def stale_trust(instance: dict) -> SystemExit:
    problem = f"stale trust on {instance['id']}"
    return DiagnosticError(
        f"{problem}; review host CAs and recreate the sandbox",
        terminal=f"{problem}: host CAs changed or cannot be verified. Check macOS trust settings and trust_host_cas.",
    )


def project_identity(workspace: Path) -> tuple[str, dict]:
    project = {"workspace": str(workspace), "access": "rw"}
    return "project-" + fingerprint(project), project


def find_slot(record: dict, image: str, use_config: bool) -> str | None:
    return next((slot for slot, data in record["slots"].items()
                 if data["image"] == image and data["use_config"] == use_config), None)


def retained_instance(image: str, workspace: Path, use_config: bool) -> dict | None:
    key, _ = project_identity(workspace)
    try:
        if not (get_private_root() / "state" / f"{key}.json").is_file():
            return None
        with state_lock(key) as state:
            record = read_project(state, key)
            if record and find_slot(record, image, use_config):
                return record["instance"]
    except OSError as error:
        raise SystemExit(f"sbx: cannot check retained disk: {error}") from None
    return None


def begin(state: int, key: str, record: dict, operation: str, **fields) -> str:
    op = uuid4().hex
    record["intent"] = {"operation": operation, "id": op, **fields}
    save_project(state, key, record)
    return op


def inspect(container: Path, record: dict) -> str | None:
    disk = get_disk(record)
    if record["run_id"]:
        return Workspace(container, disk, make_instance(record)).inspect()
    require_detached(disk)
    require_idle_project(container, record)
    return "stopped"


class Run:
    """Operations on one VM generation under the workspace and disk locks."""

    def __init__(self, container: Path, state: int, key: str, record: dict):
        self.state = state
        self.key = key
        self.record = record
        self.scope = ownership.Scope(record["instance"]["id"], record["run_id"])
        self.vm = Workspace(container, get_disk(record), make_instance(record))
        self.tasks = record["tasks"]
        self.processes = record["processes"]

    def check(self) -> None:
        check_record(self.state, self.key, self.record)
        self.vm.disk.verify_file()

    def save(self) -> None:
        save_project(self.state, self.key, self.record)

    def begin(self, operation: str, **fields) -> str:
        return begin(self.state, self.key, self.record, operation, **fields)

    def acknowledge(self, operation: str) -> None:
        try:
            self.vm.acknowledge(operation)
        except (SystemExit, OSError) as error:
            if isinstance(error, SystemExit) and isinstance(error.code, int):
                raise
            # The authoritative outcome is already durable. The VM owns this temporary file.
            write_diagnostic(f"sbx: could not remove a saved reply for {self.scope.vm_id}", is_warning=True)

    def query(self, operation: str, *args) -> dict:
        self.check()
        op = uuid4().hex
        result = getattr(self.vm, operation)(op, *args)
        self.check()
        self.acknowledge(op)
        if result["state"] == "error":
            raise Uncertain(f"sbx: {result['error']}")
        return result

    def inventory(self, *, rejected_slot: str | None = None, cleaning: str | None = None) -> None:
        data = self.query("inventory")
        if rejected_slot:
            slot = self.record["slots"][rejected_slot]
            for item in data["slots"]:
                if item["slot"] == rejected_slot and item["identity"] == slot["generation"]["identity"]:
                    slot.setdefault("parent", item["parent"])
        slots = {slot: {"slot": slot, "identity": item["generation"]["identity"], "parent": item["parent"]}
                 for slot, item in self.record["slots"].items() if "parent" in item}
        tasks = {}
        for task, entry in self.tasks.items():
            processes = sorted(pid for pid, item in self.processes.items() if item["container"] == task)
            tasks[task] = {"container": task, "processes": processes,
                           **{field: entry[field] for field in ("slot", "parent", "pid", "start")}}
        for row in data["containers"]:
            row["processes"].sort()
        if cleaning is not None:
            # A different in-flight admission cannot authorize reuse or retirement,
            # but cannot keep this independently verified Process alive either.
            task = self.processes[cleaning]["container"]
            slot = self.tasks[task]["slot"]
            observed = next((row for row in data["containers"] if row["container"] == task), None)
            if (observed and slots[slot] in data["slots"] and cleaning in observed["processes"]
                    and all(observed[key] == tasks[task][key] for key in ("slot", "parent", "pid", "start"))):
                return
            raise SystemExit(f"sbx: cannot verify Process inventory for {self.scope.vm_id}")
        if ({item["slot"]: item for item in data["slots"]} != slots
                or {item["container"]: item for item in data["containers"]} != tasks):
            raise SystemExit(f"sbx: cannot verify workspace inventory for {self.scope.vm_id}")

    def mutate(self, action: str, call: Callable[[str], dict], *, proof: dict | None = None, **fields) -> None:
        self.check()
        if self.record["intent"]:
            raise SystemExit(f"sbx: unresolved operation on {self.scope.vm_id}")
        if action == "prepare":
            self.processes[fields["process"]] = {"container": fields["container"], "proof": proof}
            self.record["phase"] = "ready"
        op = self.begin(action, **fields)
        try:
            result = call(op)
        except NotSubmitted:
            self.check()
            self.record["intent"] = None
            self.save()
            raise
        self.complete(result)

    def recover_reply(self, *, preview: bool = False) -> bool:
        intent = self.record["intent"]
        if not intent:
            return True
        action = intent["operation"]
        if action not in GUEST_MUTATIONS or intent.get("failed"):
            return False
        fields = {}
        if action == "ensure":
            slot = intent["slot"]
            fields = {"container": intent["container"], "slot": slot,
                      "identity": self.record["slots"][slot]["generation"]["identity"]}
        self.check()
        try:
            result = self.vm.observe(intent["id"], action, **fields)
        except Uncertain:
            return False
        if not preview:
            self.complete(result)
        return True

    def complete(self, result: dict) -> None:
        self.check()
        intent = self.record["intent"]
        action = intent["operation"]
        if result["state"] == "error":
            if action in ("prepare", "release"):
                self.record["intent"] = None
                self.save()
                self.clean(intent["process"], {})
                self.acknowledge(intent["id"])
                raise SystemExit(f"sbx: {result['error']}")
            # An unsafe mount is detected before task creation or after a confirmed start,
            # never for a pending SDK Start. Only an exact, idle inventory clears it.
            if action == "ensure" and result["error"] == "workspace mount or target does not match the reviewed grants":
                self.inventory(rejected_slot=intent["slot"])
                self.record["intent"] = None
                self.save()
                self.acknowledge(intent["id"])
                raise SystemExit(f"sbx: {result['error']}")
            intent["failed"] = True
            self.save()
            self.acknowledge(intent["id"])
            raise SystemExit(f"sbx: {result['error']}; unresolved {action} for {self.scope.vm_id}. "
                             "Preserve the disk and check sbx ls before further action.")
        if action == "bootstrap":
            self.record["phase"] = "ready"
        elif action == "ensure":
            slot = intent["slot"]
            data = self.record["slots"][slot]
            data["parent"] = result["parent"]
            data["history"].update(intent["targets"])
            self.tasks[intent["container"]] = {field: result[field] for field in ("slot", "parent", "pid", "start")}
            self.tasks[intent["container"]]["shares"] = intent["shares"]
        elif action == "release":
            self.processes[intent["process"]]["stamp"] = {"pid": result["pid"], "start": result["start"]}
        elif action == "retire":
            del self.tasks[intent["container"]]
        elif action == "shutdown":
            self.record["phase"] = "stopping"
        self.record["intent"] = None
        self.save()
        self.acknowledge(intent["id"])

    def binding(self, process: str, proof: dict) -> str:
        return fingerprint({"scope": asdict(self.scope), "process": process, "proof": proof})

    def status(self, process: str) -> dict:
        owner = self.processes[process]
        reply = self.query("status", owner["container"], process)
        if reply["state"] not in (("running", "exited") if "stamp" in owner else ("prepared",)):
            raise Uncertain(f"sbx: uncertain Process status for {self.scope.vm_id}")
        return reply

    def stop_statuses(self) -> dict:
        if self.record["phase"] not in ("ready", "draining"):
            return {}
        self.inventory()
        return {process: self.status(process) for process in self.processes}

    def clean(self, process: str, status: dict) -> None:
        self.check()
        owner = self.processes[process]
        if ownership.check_lease(self.state, self.scope, process, owner["proof"]) is ownership.Ownership.UNKNOWN:
            raise Uncertain(f"sbx: cannot verify Process ownership for {self.scope.vm_id}")
        if "clean" in owner:
            raise Uncertain(f"sbx: unresolved clean on {self.scope.vm_id}")
        if "exit" in status:
            owner["exit"] = status["exit"]
        op = owner["clean"] = uuid4().hex
        self.save()
        try:
            result = self.vm.clean(op, owner["container"], process)
        except NotSubmitted:
            self.check()
            del owner["clean"]
            self.save()
            raise
        self.finish_clean(process, result)

    def finish_clean(self, process: str, result: dict) -> None:
        self.check()
        owner = self.processes[process]
        if result["state"] != "clean" or ("exit" in owner and owner["exit"] != result["exit"]):
            raise Uncertain(f"sbx: cannot verify guest cleanup for {self.scope.vm_id}")
        held = ownership.check_lease(self.state, self.scope, process, owner["proof"])
        if held is ownership.Ownership.UNKNOWN:
            raise Uncertain(f"sbx: unverifiable Process ownership for {self.scope.vm_id}")
        if held is ownership.Ownership.LIVE and "stamp" in owner:
            write_state(self.state, "exit-" + process, {
                "binding": fingerprint({self.binding(process, owner["proof"]): result["exit"]}), "exit": result["exit"],
            })
        del self.processes[process]
        if not self.processes:
            self.record["phase"] = "draining"
        self.save()
        ownership.discard(self.state, self.scope, process, owner["proof"])
        self.acknowledge(owner["clean"])

    def recover_clean(self, process: str) -> None:
        op = self.processes[process]["clean"]
        self.finish_clean(process, self.vm.observe(op, "clean"))

    def recover_cleans(self, *, preview: bool = False) -> None:
        for process, owner in list(self.processes.items()):
            if "clean" in owner:
                try:
                    if preview:
                        self.vm.observe(owner["clean"], "clean")
                    else:
                        self.recover_clean(process)
                except Uncertain as error:
                    raise SystemExit(f"sbx: unresolved clean for {self.scope.vm_id}") from error

    def recover_peers(self) -> None:
        self.recover_cleans()
        evidence = {process: ownership.check_lease(self.state, self.scope, process, owner["proof"])
                    for process, owner in self.processes.items()}
        # A whole-VM recovery can be confirmed separately when no owner remains.
        # A surviving peer must never need to exit just to release a lost sibling.
        if ownership.Ownership.LIVE not in evidence.values() or ownership.Ownership.UNKNOWN in evidence.values():
            return
        for process, state in evidence.items():
            if state is ownership.Ownership.LOST:
                status = self.status(process)
                self.inventory(cleaning=process)
                self.clean(process, status)
        if self.tasks.keys() - {owner["container"] for owner in self.processes.values()}:
            self.drain()

    def drain(self) -> None:
        if self.record["intent"] or any("clean" in owner for owner in self.processes.values()):
            return
        self.inventory()
        active = {owner["container"] for owner in self.processes.values()}
        for task in self.tasks.keys() - active:
            self.mutate("retire", lambda op: self.vm.retire(op, task), container=task)
        if not self.tasks:
            self.inventory()
            self.mutate("shutdown", self.vm.shutdown)
            self.stop("running")

    def stop(self, status: str | None) -> None:
        self.check()
        run = self.scope.generation
        if self.tasks or self.processes or self.vm.inspect() != status:
            raise SystemExit(f"sbx: VM changed before stopping {run}")
        self.check()
        if status == "running":
            self.begin("stop")
            self.vm.transition("stop")
            status = "stopped"
        release_gateway(self.state, run)
        if status == "stopped":
            self.check()
            self.begin("delete")
            self.vm.transition("delete")
        require_detached(self.vm.disk)
        self.check()
        self.record.update(last_run=run, run_id=None, intent=None)
        for field in RUN_FIELDS:
            self.record.pop(field, None)
        self.save()


def result_for(state: int, process: str, binding: str) -> int | None:
    name = "exit-" + process
    receipt = read_state(state, name)
    if receipt is None:
        return None
    code = receipt.get("exit")
    if (type(code) is not int or not 0 <= code <= 255
            or receipt != {"binding": fingerprint({binding: code}), "exit": code}):
        raise SystemExit("sbx: uncertain guest exit receipt")
    os.unlink(name + ".json", dir_fd=state)
    return code


def finish_process(run: Run, process: str, image: str, reports: ExitStack, cleanup: ExitStack) -> bool:
    if "clean" in run.processes[process]:
        run.recover_clean(process)
        run.drain()
        return True
    result = run.status(process)
    if result["state"] != "exited":
        return False
    reports.close()
    run.inventory(cleaning=process)
    remaining = len(run.processes) - 1
    can_stop = not remaining and not run.record["intent"]
    progress = cleanup.enter_context(Lifecycle("Stopping" if can_stop else "Detaching"))
    progress.resume()
    if remaining:
        noun = "Process" if remaining == 1 else "Processes"
        progress.operation(f"Sandbox  {image}", "Detaching", f"Detached ({remaining} {noun} remaining)")
    elif can_stop:
        progress.operation(f"Sandbox  {image}", "Stopping", "Stopped")
    else:
        progress.operation(f"Sandbox  {image}", "Detaching", "Detached")
    run.clean(process, result)
    run.drain()
    return True


def wait_for_exit(container: Path, key: str, scope: ownership.Scope, process: str, binding: str, image: str,
                  child: subprocess.Popen, reports: ExitStack) -> int:
    warned = False
    while True:
        attached = child.poll() is None
        with ExitStack() as locks:
            state = locks.enter_context(state_lock(key))
            code = result_for(state, process, binding)
            try:
                record = read_project(state, key)
                if code is not None:
                    if record and not record["run_id"] and record.get("last_run") == scope.generation:
                        wait_for_retirement(state, record, locks)
                    return code
                if not record or record["run_id"] != scope.generation or process not in record["processes"]:
                    raise SystemExit(f"sbx: cannot verify Process exit for {scope.vm_id}")
                # A live CLI takes over status checks during Reaper replacement or after attach ends.
                if not attached or not ownership._running(state, f"reap-{scope.generation}"):
                    locks.enter_context(lock_disk(state, record))
                    run = Run(container, state, key, record)
                    with ExitStack() as cleanup:
                        if finish_process(run, process, image, reports, cleanup):
                            code = result_for(state, process, binding)
                            if code is None:
                                raise SystemExit(f"sbx: uncertain Process exit for {scope.vm_id}")
                            if not record["run_id"]:
                                wait_for_retirement(state, record, locks)
                            return code
                        warned = False
            except (OSError, SystemExit) as error:
                if code is None:
                    code = result_for(state, process, binding)
                if code is not None:
                    write_diagnostic(f"sbx: cleanup failed for {scope.vm_id}: {error}", is_warning=True)
                    return code or (error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1)
                if not isinstance(error, (Uncertain, NotSubmitted)) or isinstance(error.code, int):
                    raise
                if not warned:
                    write_diagnostic(f"sbx: uncertain Process status for {scope.vm_id}; checking again. "
                                     "Interrupt to leave and check sbx ls.", is_warning=True)
                    warned = True
        time.sleep(0.2)


def close_client(child: subprocess.Popen) -> None:
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def runtime_records(directory: int) -> dict[str, dict]:
    try:
        records = stop_records(directory, None)
        for item in records.values():
            if item["run_id"]:
                get_disk(item).verify_file()
                if not is_network_snapshot(item.get("network")):
                    raise SystemExit(f"sbx: cannot verify network settings for {item['instance']['id']}")
            elif "last_run" in item:
                check_stopped_gateway(directory, item["last_run"])
                ownership.check_retired(directory, ownership.Scope(item["instance"]["id"], item["last_run"]))
        return records
    except (OSError, SystemExit) as error:
        if isinstance(error, SystemExit) and isinstance(error.code, int):
            raise
        raise SystemExit(f"{error}; preserve ~/.sbx/state and check sbx ls before retrying") from None


def launch(
    container: Path, image: str, host_cas: HostCAs | None, identity: os.stat_result,
    checked_workspace: Callable[[], Path], request: NetworkRequest, policy: bytes | None, grants: tuple[ShareGrant, ...],
    *, definition: Definition | None, guest_args: tuple[str, ...], defaults: dict, use_config: bool,
    checked_shares: Callable[[dict, bool, tuple[str, ...]], Shares],
) -> int:
    runtime_version = get_version()
    workspace = checked_workspace()
    key, project = project_identity(workspace)
    runtime = runtime_executable()
    network = network_executable()

    def mismatch(item: dict) -> bool:
        if not item["run_id"]:
            return False
        if "runtime_version" not in item:
            name = item["instance"]["id"]
            raise SystemExit(f"sbx: unknown runtime version for {name}; check sbx ls and sbx stop {name}")
        return item["runtime_version"] != runtime_version

    @contextmanager
    def admission():
        # Serialize only local validation and publication, never guest operations or prompts.
        with state_lock("admission") as directory:
            if any(mismatch(item) for item in runtime_records(directory).values()):
                raise SystemExit("sbx: runtime versions changed; check sbx ls and stop incompatible runs before retrying")
            yield

    with state_lock("admission") as directory:
        initial = runtime_records(directory)
    conflicts = {origin: item for origin, item in initial.items() if mismatch(item)}
    target = initial.get(key)
    del initial
    if conflicts:
        write_stderr(f"Installed sbx {runtime_version} differs from recorded runs. "
                     "To stop them separately, check sbx ls and use sbx stop ID.\n")

        def approve_shutdown(targets: list[StopTarget]) -> None:
            if {item.key: item.record for item in targets} != conflicts:
                raise SystemExit("sbx: selected Workspaces changed; check sbx ls and retry")
            confirm_stops(targets, launching=True)
            if checked_workspace() != workspace or not has_current_host_cas(host_cas):
                raise SystemExit("sbx: launch settings changed; retry")
            with ExitStack() as locks:
                directory = acquire_shutdown_lock(locks, key)
                if read_project(directory, key) != target:
                    raise SystemExit("sbx: requested Workspace changed; check sbx ls and retry")

        if stop_all(container, force=True, select=mismatch, approve=approve_shutdown):
            raise SystemExit("sbx: shutdown incomplete; check sbx ls before retrying")
        if checked_workspace() != workspace:
            raise SystemExit("sbx: workspace path changed during setup")
    fresh = request.snapshot()
    access = project_access(workspace, request.project_grants(), grants)
    trust = host_cas.fingerprint if host_cas is not None else None
    terminal = read_terminal()
    process = uuid4().hex

    def restore() -> None:
        nonlocal restored
        restored = restore_terminal(*terminal)

    restored = True
    with ExitStack() as resources:
        locks = resources.enter_context(ExitStack())
        state = locks.enter_context(state_lock(key))
        record = read_project(state, key)
        slot = find_slot(record, image, use_config) if record else None
        if not slot or record["run_id"] or definition is not None:
            locks.close()
            if record is None and access:
                checked_workspace()
                confirm_project_start(access)
                checked_workspace()
            images = locks.enter_context(state_lock("images"))
            with state_lock(key) as state:
                current = read_project(state, key)
                slot = find_slot(current, image, use_config) if current else None
            if not slot or current["run_id"] or definition is not None:
                if slot and current["slots"][slot]["trust"] != trust:
                    raise stale_trust(current["instance"])
                selection = resolve_generation(container, images, image, host_cas, definition)
                if selection is None:
                    raise SystemExit(f"sbx: {missing_build(image, use_config)}")
                base, generation = selection
                if slot:
                    active = current["slots"][slot]
                    if active["generation"] != generation or active.get("base", generation) != base:
                        raise SystemExit("sbx: a new image generation is ready but has not been applied; "
                                         "close the existing Workspace processes and retry")
                if current is None:
                    anchor = resolve_generation(container, images, "ubuntu", None)[1]
            state = locks.enter_context(state_lock(key))
            latest = read_project(state, key)
            if (record is None and access and latest is not None) or current != latest:
                raise SystemExit("sbx: sandbox changed during confirmation; retry")
            record = latest
        if conflicts:
            if key in conflicts:
                is_expected = (record and not record["run_id"] and record.get("last_run") == target["run_id"]
                               and record["instance"] == target["instance"] and record["disk"] == target["disk"])
            else:
                is_expected = record == target
            if not is_expected:
                raise SystemExit("sbx: requested Workspace changed; check sbx ls and retry")
        if checked_workspace() != workspace:
            raise SystemExit("sbx: workspace path changed during setup")
        is_new = record is None
        if is_new:
            instance = {"id": "sbx-p-" + uuid4().hex, "token": uuid4().hex, "project": project,
                        "device": identity.st_dev, "inode": identity.st_ino, "generation": anchor}
            record = {"instance": instance, "tasks": {}, "slots": {}, "processes": {}, "run_id": None,
                      "accepted": {}, "intent": None}
        else:
            instance = record["instance"]
            if (instance["project"] != project or instance["device"] != identity.st_dev
                    or instance["inode"] != identity.st_ino):
                raise SystemExit(f"sbx: workspace changed for {instance['id']}")
            intent = record["intent"]
            if intent and intent["operation"] not in GUEST_MUTATIONS:
                raise SystemExit(f"sbx: unresolved {intent['operation']} for {instance['id']}")
            if mismatch(record):
                raise SystemExit("sbx: runtime version changed; check sbx ls before retrying")
            locks.enter_context(lock_disk(state, record))
            if intent and not Run(container, state, key, record).recover_reply():
                raise SystemExit(f"sbx: unresolved {intent['operation']} for {instance['id']}; "
                                 f"check sbx stop --force {instance['id']}")
            if record["run_id"]:
                Run(container, state, key, record).recover_peers()
        name = instance["id"]
        new_slot = slot is None
        if new_slot:
            slot = uuid4().hex
            data = {"image": image, "use_config": use_config, "generation": generation, "trust": trust, "history": {}}
            if host_cas and host_cas.certificates:
                data["base"] = base
        else:
            data = record["slots"][slot]
            generation = data["generation"]
            if trust != data["trust"]:
                raise stale_trust(instance)
        try:
            args, environment = prepare_command([*generation["identity"]["command"], *guest_args],
                                                environment=defaults.get("env"), git_user=defaults["git_user"])
        except ValueError as error:
            raise SystemExit(f"sbx: cannot prepare Process: {error}") from None
        is_running = record["run_id"] is not None
        tool = os.path.basename(generation["identity"]["command"][0])
        others = tuple(record["tools"]) if is_running and record["use_config"] == use_config else ()
        shares = checked_shares(generation, is_new, others)
        snapshot = fresh

        def check_settings() -> None:
            if not has_current_host_cas(host_cas):
                raise stale_trust(instance)
            if checked_workspace() != workspace:
                raise SystemExit("sbx: workspace path changed during setup")
            if checked_shares(generation, is_new, others) != shares:
                raise SystemExit("sbx: host shares changed during admission; retry")

        def check_generation() -> None:
            verify_generation(container, "ubuntu", instance["generation"])
            if new_slot:
                verify_created_generation(container, state, image, base, generation, host_cas)
            elif "base" in data:
                verify_variant(container, image, data["base"], generation)
            else:
                verify_generation(container, image, generation)

        def check_running() -> None:
            check_record(state, key, record)
            check_generation()
            if inspect(container, record) != "running":
                raise SystemExit(f"sbx: unexpected stop for {name}; check sbx stop --force {name}")
            check_gateway(state, record["run_id"], snapshot["effective"]["forward"])
            check_settings()
            check_record(state, key, record)
            require_live(state, record)

        def check_change() -> None:
            check_running()
            with admit_mounts(container, running, shares, action="join"):
                check_settings()
            if running.mounts or changes or is_restart:
                verify_guest_mounts(container, running.name, running.mounts)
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
            if new_slot:
                locks.enter_context(state_lock("images"))
            state = locks.enter_context(state_lock(key))
            locks.enter_context(lock_disk(state, record))
            check_record(state, key, record)
            check_settings()
        if is_running:
            snapshot = record.get("network")
            if not is_network_snapshot(snapshot):
                raise SystemExit(f"sbx: cannot verify network settings for {name}; close all Processes and retry")
            if record["phase"] not in ("ready", "draining"):
                raise SystemExit(f"sbx: incomplete VM start or stop on {name}; check sbx stop --force {name}")
            running = make_instance(record)
            destinations = {mount.destination for mount in running.mounts}
            current = running_subset(shares, destinations, running.forward_agent)
            can_continue = share_record(current) == record["shares"]
            changes = mount_diff(running, shares, replacements, agent_changed=agent_changed)
            has_mount_changes = share_record(shares) != record["shares"] or history is not None
            if has_mount_changes and not changes:
                raise SystemExit(f"sbx: cannot verify host shares on {name}; close all Processes and retry")
            for target, approval in share_approvals(running.name, grants).items():
                if target in destinations and record.get("share_approvals", {}).get(target) != approval:
                    can_continue = False
                    changes += f"Project share approval required for {json.dumps(target)}.\n"
            if record["use_config"] != use_config:
                can_continue = False
                changes += ("Switch from --no-config to configured access.\n" if use_config else
                            "Switch from configured access to --no-config.\n")
        if is_running and (changes or request.snapshot(snapshot) != snapshot):
            if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
                reason = "network policy changed for"
                if changes:
                    reason = "stale shares on" if has_mount_changes else "cannot verify share approval for"
                if record["use_config"] != use_config:
                    reason = "configuration mode changed for"
                raise SystemExit(f"sbx: {reason} {name}; retry in a terminal or close all Processes to stop the VM, "
                                 "then reopen to review")
            check_change()
            locks.close()
            is_restart = should_restart(record, fresh, access, changes, can_continue=can_continue)
            if new_slot:
                locks.enter_context(state_lock("images"))
            state = locks.enter_context(state_lock(key))
            locks.enter_context(lock_disk(state, record))
            check_change()
        if history and (not is_running or is_restart):
            prepared = checked_shares(generation, True, others)
            if (prepared.agent != shares.agent or history not in prepared.mounts
                    or tuple(g for g in all_grants(prepared) if g.mount.kind != "transcripts") != all_grants(shares)):
                raise SystemExit("sbx: host shares changed during approval; review the changes and retry")
            shares = prepared
        if is_restart:
            stop_running(container, state, key, record, locks, before_stop=check_change)
            if new_slot:
                locks.enter_context(state_lock("images"))
            state = locks.enter_context(state_lock(key))
            locks.enter_context(lock_disk(state, record))
            check_record(state, key, record)
            check_settings()
            is_running = False
            snapshot = fresh

        eligible = checked_shares(generation, False, ())
        physical = current if is_running else shares
        selected = running_subset(eligible, {m.destination for m in physical.mounts}, physical.forward_agent)
        if not set(all_grants(selected)).issubset(all_grants(physical)):
            raise SystemExit("sbx: host shares changed during admission; retry")
        if is_running:
            check_running()

        @contextmanager
        def report_restart_failure():
            try:
                yield
            except (OSError, SystemExit):
                if not is_restart:
                    raise
                write_diagnostic(f"sbx: previous Processes ended, but restart of {name} was not confirmed. "
                                 "sbx kept the guest disk. Check sbx ls before retrying.", is_warning=True)
                raise

        locks.enter_context(report_restart_failure())
        effective = snapshot["effective"]
        ports = effective["forward"]
        sandbox = f"Sandbox  {image}"
        check_generation()
        workload = Instance("", "", workspace, generation, mounts=selected.mounts, forward_agent=selected.forward_agent)
        verify_share_image(container, image, workload)
        check_settings()
        startup = resources.enter_context(ExitStack())
        progress = startup.enter_context(Lifecycle("Running", has_ports=bool(ports), reverse=effective["reverse"]))
        if is_new:
            progress.operation(sandbox, "Creating", "Created")
            plan = Instance(name, "", workspace, instance["generation"], fingerprint(project), shares.mounts,
                            shares.forward_agent)
            with admit_mounts(container, plan, shares, action="create"):
                check_settings()
                reject_orphan(state, key)
                record["slots"][slot] = data
                reserve_id(state, key, instance)
                begin(state, key, record, "provision")
                try:
                    disk = provision(name, instance["generation"])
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
        if is_running:
            progress.operation(sandbox, "Reusing", "Reused")
            run = Run(container, state, key, record)
            with admit_mounts(container, run.vm.instance, physical, action="join"):
                check_settings()
            verify_guest_mounts(container, record["run_id"], run.vm.instance.mounts)
            check_running()
            with admission():
                run.check()
        else:
            if not is_new:
                progress.operation(sandbox, "Starting", "Started")
                inspect(container, record)
            run_id = "sbx-r-" + uuid4().hex
            candidate = {**record, "run_id": run_id, "runtime_version": runtime_version,
                         "shares": share_record(shares), "network": snapshot,
                         "share_approvals": {}, "use_config": use_config,
                         "phase": "starting", "tools": list(dict.fromkeys((*others, tool)))}
            run = Run(container, state, key, candidate)
            with admit_mounts(container, run.vm.instance, shares, action="create"):
                check_generation()
                require_detached(get_disk(record))
                check_settings()
                check_record(state, key, record)
                record = candidate
                with admission():
                    run.begin("create")
                run.vm.create()
            if is_new:
                progress.operation(sandbox, "Starting", "Started")
            try:
                with admit_mounts(container, run.vm.instance, shares, action="start"):
                    check_generation()
                    if run.vm.inspect() != "stopped":
                        raise SystemExit(f"sbx: expected a stopped VM for {name}")
                    check_settings()
                    run.check()
                    run.begin("start")
                    run.vm.transition("start", agent_socket=shares.agent_socket)
                    run.check()
                    run.begin("admit")
                check_settings()
                progress.operation("Network  gateway", "Starting", "Ready")
                start_gateway(network, container, state, run_id, policy, ports)
                check_running()
                verify_guest_mounts(container, run_id, run.vm.instance.mounts)
                check_running()
                run.vm.install()
                run.check()
                record["intent"] = None
                run.save()
                run.mutate("bootstrap", run.vm.bootstrap)
            except (SystemExit, OSError):
                action = record["intent"] and record["intent"]["operation"]
                if action in ("create", "admit", None):
                    run.stop("stopped" if action == "create" else "running")
                raise
        try:
            run.inventory()
            task = next((task for task, item in run.tasks.items() if item["slot"] == slot), None)
            if task is not None:
                if run.tasks[task]["shares"] != share_record(selected):
                    raise SystemExit(f"sbx: changed Container access on {name}")
            else:
                task = uuid4().hex
                if new_slot:
                    record["slots"][slot] = data
                    run.save()
                run.mutate("ensure", lambda op: run.vm.ensure(
                    op, task, slot, generation, mounts=selected.mounts, ssh=selected.forward_agent,
                    create="parent" not in data, previous=data["history"],
                ), container=task, slot=slot, targets=target_kinds(workload), shares=share_record(selected))
            check_running()
            verify_image_runtime(container, image, workload)
            run.inventory()
            reports = resources.enter_context(ExitStack())
            if ports:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(f"forward-{record['run_id']}.lease", flags, dir_fd=state)
                reports.callback(os.close, fd)
                check_private_file(fd)
                reports.enter_context(report_conflicts(fd, ports))
            proof = resources.enter_context(ownership.foreground(
                state, run.scope, process, entrypoint=Path(__file__).resolve().with_name("reap.py"),
                terminal=0 if os.isatty(0) else None, executables=(container, runtime),
            ))
            try:
                run.mutate("prepare", lambda op: run.vm.prepare(op, task, process, args, environment),
                           container=task, process=process, proof=proof)
            except (OSError, SystemExit):
                current = read_project(state, key)
                if (current and current["run_id"] == run.scope.generation and process not in current["processes"]
                        and ownership.check_lease(state, run.scope, process, proof) is ownership.Ownership.LIVE):
                    ownership.discard(state, run.scope, process, proof)
                raise
            check_running()
            run.inventory()
            resources.callback(restore)
            child = run.vm.attach(process)
            resources.callback(close_client, child)
            verify_image_runtime(container, image, workload)
            check_running()
            if not is_running:
                record["share_approvals"] = share_approvals(record["run_id"], grants)
                record["accepted"].update(source_identities(physical))
                run.save()

            def finish_startup() -> None:
                # The guest can write before release returns. Keep the locks until its reply is recorded.
                startup.close()
                if ports:
                    progress.monitoring(ports)
                if not guest_args:
                    progress.clear_for_guest()

            run.mutate("release", lambda op: run.vm.release(op, task, process, before_invoke=finish_startup),
                       container=task, process=process)
        except (SystemExit, OSError):
            progress.has_failed = True
            if not record["intent"]:
                run.check()
                if process in run.processes:
                    run.clean(process, {})
                run.drain()
            raise
        locks.close()
        code = wait_for_exit(container, key, run.scope, process, run.binding(process, proof), image, child, reports)
    return code or int(not restored)


def has_live_owners(state: int, record: dict) -> bool:
    scope = ownership.Scope(record["instance"]["id"], record["run_id"])
    return all(ownership.check_lease(state, scope, process, owner["proof"]) is ownership.Ownership.LIVE
               for process, owner in record["processes"].items())


def require_live(state: int, record: dict) -> None:
    if not has_live_owners(state, record):
        name = record["instance"]["id"]
        raise SystemExit(f"sbx: active or uncertain Processes; check sbx ps {name} before considering "
                         f"sbx stop --force {name}")


def project_index(state: int, requested: str) -> tuple[str, dict]:
    name = resolve_id(state, requested)
    index = read_state(state, name)
    if not index or not re.fullmatch(r"project-[0-9a-f]{64}", str(index.get("key"))):
        raise SystemExit(f"sbx: unknown persistent ID {name}")
    return name, index


def wait_for_retirement(state: int, record: dict, locks: ExitStack) -> None:
    name = record["instance"]["id"]
    if record["run_id"]:
        raise SystemExit(f"sbx: run still active for {name}")
    if "last_run" not in record:
        return
    scope = ownership.Scope(name, record["last_run"])
    # The Reaper needs the workspace lock to observe retirement. Keep only the pinned state directory.
    directory = os.dup(state)
    try:
        locks.close()
        ownership.check_retired(directory, scope, wait=True)
    finally:
        os.close(directory)


def acquire_shutdown_lock(locks: ExitStack, key: str) -> int:
    # Monitor polls can briefly own the project lock. Retry acquisition only, never shutdown work.
    deadline = time.monotonic() + 5
    while True:
        try:
            return locks.enter_context(state_lock(key, wait=False))
        except SystemExit as error:
            if not isinstance(error.__context__, BlockingIOError) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


@contextmanager
def locked_target(
    container: Path, action: str, requested: str, name: str, index: dict,
    expected: dict | None = None, *, batch: bool = False,
):
    key = index["key"]
    with ExitStack() as locks:
        state = acquire_shutdown_lock(locks, key) if batch else locks.enter_context(state_lock(key))
        record = read_project(state, key)
        if not record or record["instance"]["id"] != name or record["instance"]["token"] != index.get("token"):
            raise SystemExit(f"sbx: stale persistent ID {name}")
        operation = record["intent"] and record["intent"]["operation"]
        if expected is not None and record != expected:
            raise SystemExit(f"sbx: sandbox changed during confirmation: {name}")
        can_recover = action == "force" and record["run_id"] is not None
        if operation and not can_recover and not (operation == "remove" and action == "rm"):
            raise SystemExit(f"sbx: unresolved {operation} for {name}")
        fd = None
        if operation == "remove" and get_entry_info(name + ".ext4", dir_fd=state) is None:
            require_idle_project(container, record)
            status = "removed"
        else:
            fd = locks.enter_context(lock_disk(state, record))
            status = inspect(container, record)
        owners = record["processes"]
        if batch and (operation in GUEST_MUTATIONS or any("clean" in owner for owner in owners.values())):
            raise SystemExit(f"sbx: interrupted guest operation; check sbx ps {name} before using sbx stop -f {name}")
        mode = action
        if can_recover and (operation or status != "running" or not has_live_owners(state, record)):
            require_lost(state, record)
            mode = "recover"
            if operation in GUEST_MUTATIONS:
                if not Run(container, state, key, record).recover_reply(preview=True):
                    raise SystemExit(f"sbx: unresolved {operation} for {name}")
                operation = None
            completed = {"create": "stopped", "start": "running", "stop": "stopped", "delete": None}
            if operation and operation != "admit" and (operation not in completed or completed[operation] != status):
                raise SystemExit(f"sbx: unresolved {operation} for {name}")
            if not batch:
                Run(container, state, key, record).recover_cleans(preview=True)
        elif owners:
            if action == "rm":
                raise SystemExit(f"sbx: active or uncertain Processes on {name}")
            require_live(state, record)
            if action == "stop":
                raise SystemExit(f"sbx: active Processes on {name}; check sbx ps {name}, then exit them normally "
                                 f"or use sbx stop {name} --force to end all work in the VM")
        if action == "rm":
            if record["run_id"]:
                raise SystemExit(f"sbx: stop {name} before removing it")
            if "last_run" in record:
                ownership.check_retired(state, ownership.Scope(name, record["last_run"]))
        if requested != name and resolve_id(state, requested) != name:
            raise SystemExit(f"sbx: stale persistent ID {name}")
        if action == "stop" and record["run_id"] and status != "running":
            raise SystemExit(f"sbx: unexpected VM state; check sbx stop --force {name}")
        check_record(state, key, record)
        yield state, record, status, fd, mode, locks


def stop_target(container: Path, state: int, key: str, record: dict, status: str | None,
                mode: str, locks: ExitStack, *, expected_statuses: dict | None = None,
                before_stop: Callable[[], object] | None = None) -> None:
    name = record["instance"]["id"]
    if not record["run_id"]:
        wait_for_retirement(state, record, locks)
    elif status == "running":
        stop_running(container, state, key, record, locks, recover=mode == "recover",
                     expected_statuses=expected_statuses, before_stop=before_stop)
    else:
        run = Run(container, state, key, record)
        if status not in ("stopped", None) or mode != "recover":
            raise SystemExit(f"sbx: unexpected VM state; check sbx stop --force {name}")
        if before_stop:
            before_stop()
        require_lost(state, record)
        # A verified stopped or absent VM fences its entire generation.
        owners = run.processes.copy()
        run.processes.clear()
        run.tasks.clear()
        run.begin("delete")
        run.stop(status)
        for process, owner in owners.items():
            ownership.discard(state, run.scope, process, owner["proof"])
        wait_for_retirement(state, record, locks)


@dataclass(frozen=True)
class StopTarget:
    key: str
    record: dict
    status: str | None
    mode: str
    statuses: dict

    @property
    def name(self) -> str:
        return self.record["instance"]["id"]

    @property
    def workspace(self) -> str:
        return display_workspace(self.record["instance"]["project"]["workspace"])


def stop_records(state: int, select: Callable[[dict], bool] | None) -> dict[str, dict]:
    paths = os.listdir(state)
    keys = sorted(path[:-5] for path in paths if path.startswith("project-") and path.endswith(".json"))
    records = {key: read_project(state, key) for key in keys}
    if not all(records.values()):
        raise SystemExit("sbx: Workspace changed; check sbx ls")
    verified = {record["instance"]["id"] for record in records.values()}
    for path in paths:
        name = path[:-5]
        if not FULL_ID.fullmatch(name) or name in verified or not path.endswith((".json", ".ext4")):
            continue
        if path.endswith(".json") and (read_state(state, name) or {}).get("removed") is True:
            continue
        raise SystemExit(f"sbx: cannot verify ownership of {name}; preserve ~/.sbx/state and check sbx ls")
    return {key: record for key, record in records.items() if select is None or select(record)}


def preflight_stops(container: Path, action: str, select: Callable[[dict], bool] | None) -> list[StopTarget]:
    targets = []
    blocked = 0
    with state_lock("startup", wait=False) as state:
        records = stop_records(state, select)
    for key, record in records.items():
        instance = record["instance"]
        name = instance["id"]
        index = {"key": key, "token": instance["token"]}
        try:
            with locked_target(container, action, name, name, index, record, batch=True) as locked:
                state, current, status, _, mode, locks = locked
                if not current["run_id"]:
                    wait_for_retirement(state, current, locks)
                else:
                    statuses = Run(container, state, key, current).stop_statuses() if status == "running" else {}
                    if mode == "recover":
                        require_lost(state, current)
                    else:
                        require_live(state, current)
                    targets.append(StopTarget(key, current, status, mode, statuses))
        except (SystemExit, OSError) as error:
            if isinstance(error, SystemExit) and isinstance(error.code, int) and error.code >= 128:
                raise
            blocked += 1
            workspace = display_workspace(instance["project"]["workspace"])
            write_diagnostic(f"{name} {workspace} (recorded Processes: {len(record['processes'])}): {error}")
    if blocked:
        raise SystemExit(f"sbx: {blocked} blocked; check sbx ps and resolve errors before considering sbx stop -af")
    return targets


def confirm_stops(targets: list[StopTarget], *, launching: bool = False) -> None:
    if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
        raise SystemExit("sbx: confirmation requires input and stderr on a terminal")
    rows = [(target.name, target.record.get("runtime_version", "?"),
             "running" if target.status == "running" else "stale",
             str(len(target.record["processes"])), target.workspace) for target in targets]
    print_table(("ID", "VERSION", "STATE", "PROCESSES", "WORKSPACE"), rows,
                status_colors=PROJECT_COLORS, stack_below=108, stderr=True)
    warning = format_diagnostic(
        "Counts show recorded Processes. Lost launchers can leave unseen jobs. Stopping running VMs ends "
        "all Processes and descendants, including background jobs. You may lose unsaved work. Clearing "
        "stale runs cannot restore it. sbx keeps all guest disks.", is_warning=True,
    )
    question = "Stop or clear all listed runs" + (" and continue this launch" if launching else "")
    if read_confirmation(f"{warning}\n{question}? [y/N] ").lower() not in ("y\n", "yes\n"):
        raise SystemExit("sbx: cancelled")


def stop_all(container: Path, *, force: bool, select: Callable[[dict], bool] | None = None,
             approve: Callable[[list[StopTarget]], None] | None = None) -> int:
    """Reapply select to verified records on every scan. Never extend consent to a new run."""
    action = "force" if force else "stop"
    targets = preflight_stops(container, action, select)
    if force and approve:
        approve(targets)
    elif force and targets:
        confirm_stops(targets)
    if targets and preflight_stops(container, action, select) != targets:
        raise SystemExit("sbx: selected Workspaces changed; check sbx ls and retry")
    remaining = {target.key: target for target in targets}
    failed_runs = set()

    def check_selection() -> None:
        with state_lock("startup", wait=False) as state:
            current = {key: record for key, record in stop_records(state, select).items()
                       if record["run_id"] and record["run_id"] not in failed_runs}
            if current != {key: item.record for key, item in remaining.items()}:
                raise SystemExit("sbx: selected Workspaces changed; check sbx ls and retry")
            for item in remaining.values():
                if item.mode == "recover":
                    require_lost(state, item.record)
                else:
                    require_live(state, item.record)

    def before_stop() -> None:
        # A failed selection check invalidates the batch; a VM operation can fail independently.
        nonlocal started
        check_selection()
        started = True

    for target in targets:
        started = False
        try:
            index = {"key": target.key, "token": target.record["instance"]["token"]}
            with locked_target(container, action, target.name, target.name, index, target.record, batch=True) as locked:
                state, current, status, _, mode, locks = locked
                if (status, mode) != (target.status, target.mode):
                    raise SystemExit(f"sbx: sandbox changed during confirmation: {target.name}")
                stop_target(container, state, target.key, current, status, mode, locks,
                            expected_statuses=target.statuses, before_stop=before_stop)
        except (SystemExit, OSError) as error:
            if isinstance(error, SystemExit) and isinstance(error.code, int) and error.code >= 128:
                raise
            failed_runs.add(target.record["run_id"])
            write_diagnostic(f"{target.name} {target.workspace}: stop failed ({error}); check sbx ls")
            if not started:
                return 1
        else:
            result = "Stopped" if target.status == "running" else "Cleared stale run for"
            write_stderr(f"{result} {target.name} {escape_controls(target.workspace)}\n")
        del remaining[target.key]
    if failed_runs:
        return 1
    check_selection()
    if not targets and select is None:
        write_stderr("All workspaces are stopped.\n")
    return 0


def manage(container: Path, action: str, requested: str) -> int:
    with state_lock("startup") as state:
        name, index = project_index(state, requested)
    key = index["key"]

    with locked_target(container, action, requested, name, index) as (state, record, status, _, mode, locks):
        if action == "stop" or (action == "force" and not record["run_id"]):
            stop_target(container, state, key, record, status, mode, locks)
            return 0
    confirm(record, status or "absent", mode, removal_id=requested if action == "rm" else "")
    with locked_target(container, action, requested, name, index, record) as locked:
        state, current, observed, fd, current_mode, locks = locked
        if (current, observed, current_mode) != (record, status, mode):
            raise SystemExit(f"sbx: sandbox changed during confirmation: {name}")
        if action == "rm":
            with Lifecycle("Removing") as progress:
                progress.operation(sandbox_label(record), "Removing", "Removed")
                if fd is not None:
                    begin(state, key, record, "remove")
                    inspect(container, record)
                    check_record(state, key, record)
                    if resolve_id(state, requested) != name:
                        raise SystemExit(f"sbx: stale persistent ID {name}")
                    check_disk_entry(state, get_disk(record), fd)
                    os.unlink(name + ".ext4", dir_fd=state)
                    os.fsync(state)
                write_state(state, name, {**index, "removed": True})
                os.unlink(key + ".json", dir_fd=state)
                os.fsync(state)
        else:
            if mode == "recover":
                run = Run(container, state, key, record)
                if record["intent"] and record["intent"]["operation"] in GUEST_MUTATIONS and not run.recover_reply():
                    raise SystemExit(f"sbx: unresolved guest operation for {name}")
                run.recover_cleans()
            stop_target(container, state, key, record, status, mode, locks)
    return 0


def sandbox_label(record: dict) -> str:
    return "Sandbox  " + ", ".join(sorted({slot["image"] for slot in record["slots"].values()}))


def require_lost(state: int, record: dict) -> None:
    scope = ownership.Scope(record["instance"]["id"], record["run_id"])
    for process, owner in record["processes"].items():
        if ownership.check_lease(state, scope, process, owner["proof"]) is not ownership.Ownership.LOST:
            raise SystemExit(f"sbx: active or uncertain Processes on {scope.vm_id}")


def stop_running(
    container: Path, state: int, key: str, record: dict, locks: ExitStack, *, recover: bool = False,
    before_stop: Callable[[], object] | None = None, expected_statuses: dict | None = None,
) -> None:
    run = Run(container, state, key, record)
    run.check()
    if run.vm.inspect() != "running":
        raise SystemExit(f"sbx: VM changed before stopping {run.scope.generation}")
    statuses = run.stop_statuses()
    if expected_statuses is not None and statuses != expected_statuses:
        raise SystemExit(f"sbx: Process status changed for {run.scope.vm_id}")
    with Lifecycle("Stopping") as progress:
        progress.operation(sandbox_label(record), "Stopping", "Stopped")
        if before_stop:
            before_stop()
        run.check()
        if recover:
            require_lost(state, record)
        else:
            require_live(state, record)
        if record["phase"] in ("ready", "draining"):
            for process, status in statuses.items():
                run.clean(process, status)
            run.drain()
        else:
            run.stop("running")
        wait_for_retirement(state, record, locks)


def reconcile(scope: ownership.Scope, observe: ownership.Observe) -> bool:
    with state_lock(scope.vm_id) as state:
        index = read_state(state, scope.vm_id)
    if not index or index.get("removed"):
        return False
    key = index.get("key")
    if not isinstance(key, str) or not re.fullmatch(r"project-[0-9a-f]{64}", key):
        raise SystemExit("sbx: invalid workspace index")
    with state_lock(key) as state:
        record = read_project(state, key)
        if (not record or record["run_id"] != scope.generation or record["instance"]["id"] != scope.vm_id
                or record["instance"]["token"] != index.get("token")):
            return False
        with lock_disk(state, record):
            run = Run(container_executable(), state, key, record)
            if not run.recover_reply() and record["intent"]["operation"] not in GUEST_MUTATIONS:
                return False
            if not run.processes and (record["intent"] or {}).get("failed"):
                return False
            if record["phase"] == "stopping":
                run.stop("running")
                return False
            if record["phase"] not in ("ready", "draining"):
                return False
            should_check_vm = False
            for process, owner in list(run.processes.items()):
                if (record["intent"] or {}).get("process") == process:
                    should_check_vm = True
                    continue
                evidence = observe(state, process, owner["proof"])
                if (evidence is ownership.Ownership.UNKNOWN and
                        ownership.check_lease(state, scope, process, owner["proof"]) is ownership.Ownership.UNKNOWN):
                    should_check_vm = True
                    continue
                try:
                    if "clean" in owner:
                        run.recover_clean(process)
                        continue
                    status = run.status(process)
                    if evidence is ownership.Ownership.LOST or status["state"] == "exited":
                        run.inventory(cleaning=process)
                        run.clean(process, status)
                except (Uncertain, NotSubmitted):
                    should_check_vm = True
            if should_check_vm:
                # Only a verified stop fences the generation. Leave its records for confirmed cleanup.
                try:
                    if run.vm.inspect() in ("stopped", None):
                        return False
                except SystemExit as error:
                    if isinstance(error.code, int):
                        raise
                    return True
            active = {owner["container"] for owner in run.processes.values()}
            if run.tasks.keys() - active or not run.processes:
                run.drain()
            return record["run_id"] is not None
