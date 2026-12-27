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
from ..runtime.container import BindMount, Instance, run_transition
from ..runtime.network import network_executable, start_network
from ..runtime.process import read_terminal
from ..settings import NetworkRequest, is_network_snapshot, load_defaults, load_project_defaults, merge_launch_defaults
from ..state import check_private_file, get_private_root, read_state, state_lock, write_state
from ..terminal import print_table
from .admission import admit_mounts
from .client import ClientNotStarted, remove_receipt, run_guest, verify_started
from .publish import report_conflicts, start_monitor
from .shares import ShareGrant, Shares
from .targets import verify_stopped_targets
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
def network_lease(state: int, key: str) -> Iterator[int]:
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
            with network_lease(state, "forward-" + name) as lease:
                start_monitor(container, name, ports, gateway, lease)

    with network_lease(state, "network-" + name) as lease:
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
    instance = record["instance"]
    if read_state(state, instance["id"]) != {"key": key, "token": instance["token"]}:
        raise SystemExit(f"sbx: inconsistent ownership index for {instance['id']}")
    return record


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
    if "profile" in project:
        return f"legacy={project['profile']}" if project["profile"] else "legacy"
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
            raise SystemExit("sbx: replacement files require approval in a terminal")
        raise SystemExit("sbx: project access requests require approval in a terminal")
    question = ("Accept the replacement files for this disk and allow this access until the VM stops?"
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


def should_restart(record: dict, fresh: dict, access: str) -> bool:
    name = record["instance"]["id"]
    if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
        raise SystemExit(f"sbx: network policy changed for {name}; "
                         "retry in a terminal or close all sessions and retry")
    prompt = (
        f"Network settings changed for {name}. Active sessions: {len(record['sessions'])}.\n"
        "Current access remains in effect until the VM stops.\n"
        f"{network_diff(record['network'], fresh)}"
        "1. Restart sandbox and apply changes\n2. Continue with current settings\n3. Cancel\nChoice [3]: "
    )
    choice = read_confirmation(prompt)
    if choice == "2\n":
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

    def target(state: int) -> tuple[dict, str]:
        record = read_project(state, key)
        if not record or record["instance"]["id"] != name or record["instance"]["token"] != index.get("token"):
            raise SystemExit(f"sbx: stale persistent ID {name}")
        if record["intent"]:
            raise SystemExit(f"sbx: unresolved {record['intent']['operation']} for {name}")
        status = inspect(container, record["instance"])
        sessions = record["sessions"]
        if action == "recover":
            if any(is_live(state, nonce) for nonce in sessions):
                raise SystemExit(f"sbx: active sessions on {name}")
            if not sessions or status != "running":
                raise SystemExit(f"sbx: no recoverable sessions on {name}")
        elif sessions:
            if action == "rm" or status != "running" or not all(is_live(state, peer) for peer in sessions):
                raise SystemExit(f"sbx: active or uncertain sessions on {name}")
            if action == "stop":
                raise SystemExit(f"sbx: active sessions on {name}; exit them normally or use sbx stop {name} --force")
        if action == "rm" and status != "stopped":
            raise SystemExit(f"sbx: stop {name} before removing it")
        # Another project can reserve this prefix while we wait for the lock or confirmation.
        if requested != name and resolve_id(state, requested) != name:
            raise SystemExit(f"sbx: stale persistent ID {name}")
        return record, status

    with state_lock(key) as state:
        record, status = target(state)
        if action == "force" and status == "stopped":
            check_stopped_gateway(state, name)
            return 0
        if action == "stop":
            if status == "running":
                transition(container, state, key, record, "stop")
            return 0
    confirm(record, status, action)
    with state_lock(key) as state:
        if target(state) != (record, status):
            raise SystemExit(f"sbx: sandbox changed during confirmation: {name}")
        if action == "rm":
            transition(container, state, key, record, "delete")
        else:
            stop_running(container, state, key, record, recover=action == "recover")
    return 0


def stop_running(
    container: Path, state: int, key: str, record: dict, *, recover: bool = False,
    before_stop: Callable[[], object] | None = None,
) -> None:
    """Caller holds the project lock and has revalidated the confirmed running snapshot."""
    name = record["instance"]["id"]
    sessions = record["sessions"]
    if sessions:
        # A launcher can exit while we wait for the guest to prove delivery of every exec.
        verify_started(container, name, sessions)
        if read_project(state, key) != record or inspect(container, record["instance"]) != "running":
            raise SystemExit(f"sbx: sandbox changed while checking sessions: {name}")
    if before_stop:
        before_stop()
    if not recover and not all(is_live(state, peer) for peer in sessions):
        raise SystemExit(f"sbx: uncertain session on {name}")
    transition(container, state, key, record, "stop")


def begin(state: int, key: str, record: dict, operation: str) -> None:
    record["intent"] = {"operation": operation, "id": uuid4().hex}
    save_project(state, key, record)


def share_record(shares: Shares) -> dict:
    if not shares.mounts and not shares.forward_agent:
        return {}
    builtin_count = len(shares.mounts) - len(shares.additional_sources)
    record = {
        # Built-in access is fixed by kind; only additional mounts specify an access mode.
        "mounts": [{key: value for key, value in asdict(mount).items() if value is not None}
                   for mount in shares.mounts],
        "forward_agent": shares.forward_agent,
        "identity": fingerprint({"mounts": shares.mount_ids[:builtin_count], "agent": shares.agent}),
    }
    if shares.additional_sources:
        record["additional"] = [
            {"source": grant.source, "identity": list(grant.identity), "hops": list(map(list, grant.hops))}
            for grant in shares.additional
        ]
    return record


def replaced_files(record: dict, shares: Shares) -> tuple[ShareGrant, ...]:
    instance = record["instance"]
    original = instance.get("shares", {})
    current = share_record(shares)
    accepted = record.get("accepted_files", {})
    replacements = []
    # Only a file's leaf identity can differ from the immutable container label.
    for grant, saved, observed in zip(shares.additional, original.get("additional", ()), current.get("additional", ())):
        if grant.mount.kind == "file":
            if observed["identity"] != accepted.get(grant.mount.destination, saved["identity"]):
                replacements.append(grant)
            observed["identity"] = saved["identity"]
    if current != original:
        raise SystemExit(f"sbx: stale shares on {instance['id']}; review the original host shares. "
                         "If you still trust them, restore them and retry. "
                         "Back up guest files before replacing the disk.")
    return tuple(replacements)


def share_approvals(run_id: str, grants: tuple[ShareGrant, ...]) -> dict[str, str]:
    return {grant.mount.destination: fingerprint({"run": run_id, "grant": asdict(grant)}) for grant in grants}


def make_instance(instance: dict) -> Instance:
    project = instance["project"]
    shares = instance.get("shares", {})
    return Instance(instance["id"], fingerprint(instance), Path(project["workspace"]), instance["generation"],
                    fingerprint(project), mounts=tuple(BindMount(**mount) for mount in shares.get("mounts", ())),
                    forward_agent=shares.get("forward_agent", False))


def inspect(container: Path, instance: dict, *, for_launch: bool = False) -> str:
    status = make_instance(instance).inspect(container, for_launch=for_launch)
    if status is None:
        raise SystemExit(f"sbx: missing sandbox {instance['id']}")
    return status


def transition(container: Path, state: int, key: str, record: dict, action: str) -> None:
    begin(state, key, record, action)
    title, result = ("Stopping", "Stopped") if action == "stop" else ("Removing", "Removed")
    with Lifecycle(title) as progress:
        progress.operation(f"Sandbox  {record['instance']['project']['image']}", title, result)
        complete_transition(container, state, key, record)


def complete_transition(
    container: Path, state: int, key: str, record: dict, *, agent_socket: str | None = None, replacing: bool = False,
) -> None:
    instance = record["instance"]
    action = record["intent"]["operation"]
    run_transition(container, action, instance["id"], agent_socket=agent_socket)
    if action == "delete":
        os.unlink(key + ".json", dir_fd=state)
        os.fsync(state)
        return
    expected = "running" if action == "start" else "stopped"
    if inspect(container, instance) != expected:
        raise SystemExit(f"sbx: cannot confirm {action} for {instance['id']}")
    if action == "start":
        if replacing and read_project(state, key) != record:
            raise SystemExit(f"sbx: sandbox changed during start: {instance['id']}")
        # Consent belongs to one execution, even if the same disk returns to zero sessions.
        record["run_id"] = record["intent"]["id"]
    if action == "stop":
        release_gateway(state, instance["id"])
        for nonce in record["sessions"]:
            os.unlink(nonce + ".lease", dir_fd=state)
        record["sessions"] = []
        record.pop("share_approvals", None)
    record["intent"] = None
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
            record = read_project(state, key)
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
                    status = make_instance(instance).inspect(container)
                    if status is None:
                        status = "missing" if is_terminal else "unknown"
                        raise SystemExit(f"sbx: missing sandbox {instance['id']}")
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


def create(
    container: Path, state: int, key: str, record: dict, shares: Shares, check_shares: Callable[[], Shares],
) -> None:
    instance = record["instance"]
    runtime = make_instance(instance)
    verify_share_image(container, instance["project"]["image"], runtime)
    with admit_mounts(container, runtime, shares, action="create"):
        if check_shares() != shares:
            raise SystemExit("sbx: host shares changed during admission; retry")
        reserve_id(state, key, instance)
        begin(state, key, record, "create")
        runtime.create(container)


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
    *, guest_args: tuple[str, ...], defaults: dict, use_config: bool, checked_shares: Callable[[dict], Shares],
) -> int:
    workspace = checked_workspace()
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
        is_running = False
        if not is_new:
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
            is_running = inspect(container, instance, for_launch=True) == "running"
            if is_running:
                snapshot = record.get("network")
                if not record.get("run_id") or not is_network_snapshot(snapshot):
                    raise SystemExit(f"sbx: cannot verify network settings for {instance['id']}; "
                                     "close all sessions and retry")
                check_gateway(state, instance["id"], snapshot["effective"]["forward"])
            else:
                if record["sessions"]:
                    raise SystemExit(f"sbx: sessions on stopped sandbox {instance['id']}")
                check_stopped_gateway(state, instance["id"])
        else:
            instance = {
                "id": "sbx-p-" + uuid4().hex, "token": uuid4().hex, "project": project,
                "device": identity.st_dev, "inode": identity.st_ino, "generation": generation, "trust": trust,
            }
            shares = checked_shares(generation)
            if metadata := share_record(shares):
                instance["shares"] = metadata
            if host_cas and host_cas.certificates:
                instance["base"] = base
            record = {"instance": instance, "sessions": []}

        replacements = ()
        if not is_new and instance.get("shares", {}).get("additional"):
            selected = checked_shares(instance["generation"])
            checked_workspace()
            replacements = replaced_files(record, selected)
            if replacements:
                if is_running:
                    raise SystemExit(f"sbx: stale shares on {instance['id']}; a shared file was replaced. "
                                     "Close all sessions to stop the VM, then reopen it to review the replacement.")
                access = (f"Mac files were replaced. sbx will keep guest disk {instance['id']} and remember the "
                          "new files after verification.\n")
                access += project_access(workspace, request.project_grants(), grants, replacements=replacements)

        def check_shares(expected: str | None = None) -> Shares:
            if expected and inspect(container, instance, for_launch=True) != expected:
                raise SystemExit(f"sbx: expected a {expected} container {instance['id']}")
            current = checked_shares(instance["generation"])
            if expected is None or current.additional_sources:
                checked_workspace()
            if replaced_files(record, current) != replacements:
                raise SystemExit("sbx: host shares changed during admission; retry")
            if is_running and grants:
                approvals = record.get("share_approvals")
                required = share_approvals(record["run_id"], grants)
                if not isinstance(approvals, dict) or not required.items() <= approvals.items():
                    raise SystemExit(f"sbx: cannot verify share approval for {instance['id']}; "
                                     "review Mac grants or close all sessions and retry")
            return current

        def check_admission(expected: str) -> None:
            if replacements and not has_current_host_cas(host_cas):
                raise stale_trust(instance)
            if check_shares(expected) != shares:
                raise SystemExit("sbx: host shares changed during admission; retry")
            if replacements and read_project(state, key) != record:
                raise SystemExit(f"sbx: sandbox changed during admission: {instance['id']}")

        has_network_change = is_running and request.snapshot(snapshot) != snapshot

        def check_retained() -> Shares:
            if "base" not in instance:
                verify_generation(container, image, instance["generation"])
            else:
                verify_variant(container, image, instance["base"], instance["generation"])
            current = check_shares("running" if is_running else "stopped")
            if is_running and current.additional_sources:
                with admit_mounts(container, make_instance(instance), current, action="join"):
                    checked_workspace()
                if has_network_change:
                    verify_session_mounts(container, instance["id"], current.mounts)
            if not has_network_change:
                return current
            if not has_current_host_cas(host_cas):
                raise stale_trust(instance)
            if checked_workspace() != workspace:
                raise SystemExit("sbx: workspace path changed during confirmation")
            if read_project(state, key) != record:
                raise SystemExit(f"sbx: sandbox changed during confirmation: {instance['id']}")
            if is_running:
                check_gateway(state, instance["id"], snapshot["effective"]["forward"])
                if not all(is_live(state, peer) for peer in record["sessions"]):
                    raise SystemExit(f"sbx: uncertain session; check sbx stop --recover {instance['id']}")
            return current

        if access and not is_new and not is_running:
            if grants:
                check_shares("stopped")
            locks.close()
            confirm_project_start(access, replacing=bool(replacements))
            checked_workspace()
            state = locks.enter_context(state_lock(key))
            if read_project(state, key) != record:
                raise SystemExit(f"sbx: sandbox changed during confirmation: {instance['id']}")
        is_restart = False
        if has_network_change:
            check_retained()
            locks.close()
            is_restart = should_restart(record, fresh, access)
            # Keep the lock from approval validation through admission on the retained disk.
            state = locks.enter_context(state_lock(key))
            shares = check_retained()
            if is_restart:
                stop_running(container, state, key, record, before_stop=check_retained)
                is_running = False
                snapshot = fresh

        fd = os.open(nonce + ".lease", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=state)
        resources.callback(os.close, fd)
        try:
            check_private_file(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            sandbox = f"Sandbox  {image}"
            effective = snapshot["effective"]
            ports = effective["forward"]
            progress = locks.enter_context(Lifecycle("Running", has_ports=bool(ports), reverse=effective["reverse"]))
            if is_running:
                progress.operation(sandbox, "Reusing", "Reused")
            if is_new:
                progress.operation(sandbox, "Creating", "Created")
                try:
                    create(container, state, key, record, shares, check_shares)
                    verify_created_generation(
                        container, state, image, instance.get("base", instance["generation"]), generation, host_cas,
                    )
                except SystemExit as error:
                    # Launch policy can fail on a verifiably owned disk. Never clear an interrupted create.
                    if (shares.additional_sources and record.get("intent") and not isinstance(error.code, int)
                            and make_instance(instance).inspect(container) == "stopped"):
                        record["intent"] = None
                        save_project(state, key, record)
                    raise
                # A confirmed creation is an idle disk even if admission subsequently fails.
                record["intent"] = None
                save_project(state, key, record)
            elif is_restart or not has_network_change:
                shares = check_retained()
                if not is_running and shares.additional_sources:
                    verify_stopped_targets(container, make_instance(instance))
            if is_running:
                checked_workspace()
                record["sessions"].append(nonce)
                save_project(state, key, record)
            else:
                progress.operation(sandbox, "Starting", "Started")
                with admit_mounts(container, make_instance(instance), shares, action="start"):
                    checked_workspace()
                    check_admission("stopped")
                    record["sessions"].append(nonce)
                    # The policy belongs to this gateway, not the retained disk's ownership labels.
                    record.pop("network_policy", None)
                    record["network"] = snapshot
                    begin(state, key, record, "start")
                    if grants and not replacements:
                        record["share_approvals"] = share_approvals(record["intent"]["id"], grants)
                    complete_transition(container, state, key, record, agent_socket=shares.agent_socket,
                                        replacing=bool(replacements))
        except (OSError, SystemExit):
            if is_restart:
                write_diagnostic(f"sbx: previous sessions ended, but restart of {instance['id']} was not confirmed; "
                                 "check sbx ls before retrying", is_warning=True)
            committed = read_project(state, key)
            if committed is None or nonce not in committed["sessions"]:
                os.unlink(nonce + ".lease", dir_fd=state)
            raise
        try:
            if inspect(container, instance, for_launch=True) != "running":
                raise SystemExit(f"sbx: unexpected stop for {instance['id']}")
            if checked_workspace() != workspace:
                raise SystemExit("sbx: workspace path changed during setup")
            if not is_running:
                if shares.forward_agent:
                    check_shares()
                    make_instance(instance).prepare_ssh_agent(container)
                progress.operation("Network  gateway", "Starting", "Ready")
                start_gateway(network, container, state, instance["id"], policy, ports)
                if checked_workspace() != workspace:
                    raise SystemExit("sbx: workspace path changed during setup")
            if not has_current_host_cas(host_cas):
                raise stale_trust(instance)
            check_shares("running")
            check_gateway(state, instance["id"], ports)
            verify_session_mounts(container, instance["id"], shares.mounts)
            checked_workspace()
            check_gateway(state, instance["id"], ports)
            reports = resources.enter_context(ExitStack())
            if ports:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                lease = os.open(f"forward-{instance['id']}.lease", flags, dir_fd=state)
                reports.callback(os.close, lease)
                check_private_file(lease)
                reports.enter_context(report_conflicts(lease, ports))
            if replacements:
                check_admission("running")
                check_gateway(state, instance["id"], ports)
                # Admit the replacement and its per-run permissions in the same project record.
                record.setdefault("accepted_files", {}).update(
                    (grant.mount.destination, list(grant.identity)) for grant in replacements
                )
                if grants:
                    record["share_approvals"] = share_approvals(record["run_id"], grants)
                save_project(state, key, record)
        except (SystemExit, OSError):
            progress.has_failed = True
            locks.close()
            finish(container, key, instance, nonce)
            raise
        locks.close()

        def is_session_active(state: int) -> bool:
            current = read_project(state, key)
            return current is not None and not current["intent"] and nonce in current["sessions"]

        @contextmanager
        def receipt_lock() -> Iterator[None]:
            # The receipt probe is another exec by disk ID. Keep it on the original run.
            with state_lock(key) as state:
                if not is_session_active(state):
                    raise SystemExit(f"sbx: session ended before reading the exit status for {instance['id']}")
                yield

        try:
            with reports:
                if ports:
                    progress.monitoring(ports)
                status = run_guest(
                    container, instance, nonce, terminal, guest_args=guest_args,
                    environment=defaults.get("env"), git_user=defaults["git_user"], receipt_lock=receipt_lock(),
                )
        except ClientNotStarted:
            finish(container, key, instance, nonce)
            raise
        except (SystemExit, OSError):
            try:
                with state_lock(key) as state:
                    if is_session_active(state):
                        warning = f"sbx: uncertain session; check sbx stop --recover {instance['id']}"
                        write_diagnostic(warning, is_warning=True)
            except (SystemExit, OSError) as error:
                write_diagnostic(f"sbx: cannot check session for {instance['id']}: {error}", is_warning=True)
            raise
        try:
            finish(container, key, instance, nonce, has_receipt=True)
        except (SystemExit, OSError) as error:
            write_diagnostic(f"sbx: cleanup failed for {instance['id']}: {error}", is_warning=True)
            return status or (error.code if isinstance(error, SystemExit) and isinstance(error.code, int) else 1)
        return status


def finish(container: Path, key: str, instance: dict, nonce: str, *, has_receipt: bool = False) -> None:
    with state_lock(key) as state:
        record = read_project(state, key)
        if not record or nonce not in record["sessions"]:
            # A confirmed stop can retire both the session and its lease after the receipt read.
            try:
                os.stat(nonce + ".lease", dir_fd=state, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise SystemExit(f"sbx: session record changed for {instance['id']}")
        if record["instance"] != instance or record["intent"]:
            raise SystemExit(f"sbx: session record changed for {instance['id']}")
        record["sessions"].remove(nonce)
        try:
            if inspect(container, instance) != "running":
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
                    remove_receipt(container, instance["id"], nonce)
            finally:
                if not remaining:
                    complete_transition(container, state, key, record)
