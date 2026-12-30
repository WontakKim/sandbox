from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import time

from rich.cells import cell_len

from ..diagnostics import write_diagnostic
from ..host_cas import get_host_cas
from ..image.generations import has_image_update
from ..image.trust import has_variant_update
from ..runtime import ownership
from ..runtime.disk import disk_exists, untracked_runtime_disk_ids
from ..settings import image_source, is_network_snapshot, load_defaults, load_project_defaults, merge_launch_defaults
from ..state import get_entry_info, list_state, open_state_root, state_directory, state_lock
from ..terminal import escape_controls, print_table
from ..version import get_version
from .persistent import (
    PROJECT_COLORS, Run, check_reservations, display_image, display_workspace, group_reserved_ids, has_live_owners,
    inspect, lock_disk, project_index, read_project, resolve_id, trust_mode,
)


def report_error(error: SystemExit | OSError) -> None:
    if isinstance(error, SystemExit) and isinstance(error.code, int):
        raise error
    write_diagnostic(str(error))


def current_trust(instance: dict) -> str | None:
    workspace = Path(instance["project"]["workspace"])
    try:
        identity = workspace.lstat()
        if (identity.st_dev, identity.st_ino) != (instance["device"], instance["inode"]):
            return "unverified"
        defaults = merge_launch_defaults(load_defaults(), load_project_defaults(workspace, identity))
        roots = get_host_cas(defaults, use_config=True)
    except (OSError, ValueError):
        return "unverified"
    return roots.fingerprint if roots is not None else None


def vm_resources(vm: dict) -> tuple[int | None, int | None, int | None]:
    resources = vm["configuration"].get("resources")

    def allocation(field: str) -> int | None:
        value = resources.get(field) if isinstance(resources, dict) else None
        return value if type(value) is int and value > 0 else None

    try:
        started = datetime.fromisoformat(vm["status"].get("startedDate"))
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    except (TypeError, ValueError):
        elapsed = -1
    return allocation("cpus"), allocation("memoryInBytes"), int(elapsed) if elapsed >= 0 else None


def inspect_project(
    container: Path, state: int, key: str, record: dict, display_id: str, processes: dict | None = None,
) -> tuple[dict, int]:
    instance = record["instance"]
    name = instance["id"]
    pending = record["intent"] and record["intent"]["operation"]
    if not pending and any("clean" in owner for owner in record["processes"].values()):
        pending = "clean"
    row = {
        "id": name, **instance["project"], "state": "unresolved-" + pending if pending else "unknown",
        "runtime_version": record.get("runtime_version", "?" if record["run_id"] else None),
        "cpus": None, "memory_bytes": None, "environment_count": None, "processes": None, "uptime_seconds": None,
    }
    if pending:
        return row, 0
    try:
        if not disk_exists(state, name):
            row["state"] = "missing"
            raise SystemExit(f"sbx: missing sandbox disk {name}")
        with lock_disk(state, record, create_lock=False):
            if not record["run_id"]:
                inspect(container, record)
                row["state"] = "recovery"
                row["environment_count"] = 0
                row["processes"] = 0
                if "last_run" in record:
                    ownership.check_retired(state, ownership.Scope(name, record["last_run"]))
                return row, 0
            run = Run(container, state, key, record)
            vm = run.vm.inspect_details()
            if not vm or vm["status"]["state"] == "stopped":
                row["state"] = "stale"
                raise SystemExit(f"sbx: recorded VM is not running; check sbx stop -f {display_id}")
            row["state"] = "running"
            row["cpus"], row["memory_bytes"], row["uptime_seconds"] = vm_resources(vm)
            if record["phase"] in ("ready", "draining"):
                run.inventory()
                if processes is not None:
                    result = 0
                    for process, details in processes.items():
                        try:
                            if run.status(process)["state"] == "running":
                                details["state"] = "running"
                        except (SystemExit, OSError) as error:
                            report_error(error)
                            result = 1
                    return row, result
                row["environment_count"] = len(record["tasks"])
                if has_live_owners(state, record):
                    row["processes"] = len(record["processes"])
                if not row["processes"]:
                    row["state"] = "recovery"
            else:
                row["state"] = "recovery"
    except (SystemExit, OSError) as error:
        if row["state"] == "running":
            row["state"] = "unknown"
        report_error(error)
        return row, 1
    return row, 0


def inspect_environments(state: int, record: dict, row: dict) -> int:
    result = 0
    slots = record["slots"]
    trust = current_trust(record["instance"]) if any(data["use_config"] for data in slots.values()) else None
    row["environments"] = []
    row["ports"] = None
    if is_network_snapshot(network := record.get("network")):
        row["ports"] = {direction: network["effective"][direction] for direction in ("forward", "reverse")}
    for task in record["tasks"].values():
        slot = task["slot"]
        data = slots[slot]
        image = data["image"]
        notes = []
        if data["use_config"] and data["trust"] != trust:
            notes.append("stale-trust")
        base = data.get("base", data["generation"])
        try:
            if has_image_update(state, image, base) or ("base" in data and has_variant_update(
                state, image, base, data["trust"], data["generation"],
            )):
                notes.append("update")
        except (SystemExit, OSError) as error:
            report_error(error)
            result = 1
        count = None
        if row["processes"] is not None:
            count = sum(record["tasks"][owner["container"]]["slot"] == slot for owner in record["processes"].values())
        row["environments"].append({"id": slot, "image": display_image(image), "source": image_source(image),
                                    "mode": "shared",
                                    "trust": trust_mode(data), "notes": notes, "processes": count})
    return result


def inspect_processes(
    container: Path, state: int, key: str, record: dict, display_id: str, image: str | None,
) -> tuple[list[dict], int]:
    name = record["instance"]["id"]
    processes = {}
    for process, owner in record["processes"].items():
        environment = record["tasks"][owner["container"]]["slot"]
        slot = record["slots"][environment]
        label = display_image(slot["image"])
        if image is None or label == image:
            processes[process] = {
                "id": name, "image": label, "trust": trust_mode(slot), "state": "unknown",
                "environment_id": environment, "command": Path(slot["generation"]["identity"]["command"][0]).name,
                "uptime_seconds": max(0, int(time.time()) - owner["created"]),
                "process_id": process, "tty": "?" if owner["proof"]["terminal"] else None,
                "workspace": record["instance"]["project"]["workspace"],
            }
    if not processes:
        return [], 0
    _, result = inspect_project(container, state, key, record, display_id, processes)
    scope = ownership.Scope(name, record["run_id"])
    for process, row in processes.items():
        proof = record["processes"][process]["proof"]
        owner_state = ownership.check_lease(state, scope, process, proof)
        if owner_state is ownership.Ownership.UNKNOWN:
            row["state"] = "unknown"
            write_diagnostic(f"sbx: cannot verify Process ownership for {display_id}")
            result = 1
            continue
        row["tty"] = ownership.terminal_name(proof["terminal"])
        if owner_state is ownership.Ownership.LOST:
            row["state"] = "lost"
    return list(processes.values()), result


def _needs_inventory_lock() -> bool:
    try:
        with open_state_root() as state:
            if get_entry_info("locks", dir_fd=state) is not None:
                with state_directory(state, "locks") as locks:
                    if get_entry_info("startup.lock", dir_fd=locks) is not None:
                        return True
            return bool(list_state(state, "workspaces"))
    except FileNotFoundError:
        return False


def get_projects(
    container: Path, requested: str | None, *, list_owners: bool = False, image: str | None = None,
    state_filter: str | None = None,
) -> tuple[list[tuple[str, dict]], int]:
    installed = get_version()
    try:
        if not _needs_inventory_lock():
            if requested:
                raise SystemExit(f"sbx: unknown Workspace ID {requested}")
            for name in untracked_runtime_disk_ids():
                raise SystemExit(f"sbx: cannot verify ownership of {name}; preserve ~/.sbx/state and check sbx ls")
            return [], 0
        with state_lock("startup", wait=False, create=False) as state:
            if requested:
                target, index = project_index(state, requested)
                keys = [index["key"]]
            else:
                keys = sorted(path[:-5] for path in list_state(state, "workspaces")
                              if path.startswith("project-") and path.endswith(".json"))
            reservations = group_reserved_ids(state)
    except (SystemExit, OSError) as error:
        report_error(error)
        return [], 1

    rows = []
    verified = set()
    result = 0
    for key in keys:
        try:
            with state_lock(key, wait=False, create=False) as state:
                record = read_project(state, key)
                if requested and (not record or record["instance"]["id"] != target
                                  or record["instance"]["token"] != index.get("token")
                                  or resolve_id(state, requested) != target):
                    raise SystemExit(f"sbx: stale Workspace ID {target}")
                if not record:
                    continue
                name = record["instance"]["id"]
                verified.add(name)
                short = name[6:18]
                display_id = short if reservations.get(short) == [name] else name
                if list_owners:
                    details, status = inspect_processes(container, state, key, record, display_id, image)
                    result |= status
                    if not details:
                        continue
                    rows.extend((display_id, row) for row in details)
                else:
                    row, status = inspect_project(container, state, key, record, display_id)
                    result |= status
                    if requested:
                        result |= inspect_environments(state, record, row)
                    if state_filter and row["state"] != state_filter:
                        continue
                    rows.append((display_id, row))
            if record["run_id"] and record.get("runtime_version") != installed:
                observed = record.get("runtime_version", "unknown")
                write_diagnostic(
                    f"sbx: warning: Workspace {display_id} runtime version: {observed}; installed sbx: {installed}",
                    is_warning=True,
                )
        except (SystemExit, OSError) as error:
            report_error(error)
            result = 1
    if not requested and not result:
        try:
            with state_lock("startup", wait=False, create=False) as state:
                check_reservations(state, verified)
        except (SystemExit, OSError) as error:
            report_error(error)
            result = 1
    return rows, result


def list_projects(container: Path, output_format: str, requested: str | None, state_filter: str | None) -> int:
    projects, result = get_projects(container, requested, state_filter=state_filter)
    if output_format == "quiet":
        for name, _ in projects:
            print(name)
    elif output_format == "json":
        rows = [row for _, row in projects]
        for row in rows:
            if row["runtime_version"] == "?":
                row["runtime_version"] = None
        if requested:
            print(json.dumps(rows[0] if rows else None))
        else:
            print(json.dumps(rows))
    elif projects:
        print_projects(projects, details=bool(requested))
    return result


def list_processes(container: Path, output_format: str, requested: str | None, image: str | None) -> int:
    processes, result = get_projects(container, requested, list_owners=True, image=image)
    if output_format == "json":
        print(json.dumps([row for _, row in processes]))
        return result
    prefixes = Counter(row["process_id"][:12] for _, row in processes)
    headers = ("ID", "IMAGE", "TRUST", "STATE", "PROCESS ID", "ENVIRONMENT", "COMMAND", "UPTIME", "TTY", "WORKSPACE")
    rows = []
    for name, row in processes:
        process = row["process_id"]
        if prefixes[process[:12]] == 1:
            process = process[:12]
        if output_format == "quiet":
            print(process)
        else:
            rows.append((name, row["image"], row["trust"], row["state"], process, row["environment_id"][:12],
                         row["command"], format_uptime(row["uptime_seconds"]), row["tty"] or "-",
                         display_workspace(row["workspace"])))
    if rows:
        widths, width = table_widths(headers, rows)
        print_table(headers, rows, width=width, stack_below=sum(widths[:-1]) + 18 + 9,
                    status_colors={**PROJECT_COLORS, "lost": "yellow"})
    return result


def table_widths(headers: tuple[str, ...], rows: list[tuple]) -> tuple[list[int], int]:
    widths = [max(cell_len(escape_controls(value)) for value in column) for column in zip(headers, *rows)]
    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else sum(widths) + len(headers) + 10
    return widths, width


def format_bytes(value: int | None) -> str:
    if value is None:
        return "?"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            break
        value /= 1024
    return f"{value:.1f}".removesuffix(".0") + unit


def format_uptime(seconds: int | None) -> str:
    if seconds is None:
        return "?"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


def print_projects(projects: list[tuple[str, dict]], *, details: bool) -> None:
    headers = ("ID", "STATE", "VERSION", "CPUS", "MEMORY", "ENVIRONMENTS", "PROCESSES", "UPTIME", "WORKSPACE")
    rows = []
    colors = PROJECT_COLORS.copy()
    for name, project in projects:
        status = project["state"]
        if status.startswith("unresolved-"):
            colors[status] = "yellow"
        inactive = status == "stale"
        rows.append((name, status, project["runtime_version"] or "-",
                     "-" if inactive else str(project["cpus"] or "?"),
                     "-" if inactive else format_bytes(project["memory_bytes"]),
                     str(project["environment_count"]) if project["environment_count"] is not None else "?",
                     str(project["processes"]) if project["processes"] is not None else "?",
                     "-" if inactive else format_uptime(project["uptime_seconds"]),
                     display_workspace(project["workspace"])))
    widths, width = table_widths(headers, rows)
    if details:
        print_table(headers, rows, width=width, stack_below=width + 1, status_colors=colors)
        project = projects[0][1]
        environments = [(item["id"][:12], item["image"], item["source"], item["mode"], item["trust"],
                         str(item["processes"]) if item["processes"] is not None else "?",
                         " ".join(item["notes"]) or "-")
                        for item in project["environments"]]
        if environments:
            print()
            print_table(("ENVIRONMENT", "IMAGE", "SOURCE", "MODE", "TRUST", "PROCESSES", "NOTES"), environments,
                        width=width, stack_below=84, right_align=("PROCESSES",), status_colors=colors)
        ports = [(direction, str(port)) for direction, values in (project["ports"] or {}).items() for port in values]
        if ports:
            print()
            print_table(("DIRECTION", "PORT"), ports, width=width, stack_below=22, status_colors={})
        return
    # Allow two cells between columns and one spare cell beside WORKSPACE
    # so Rich can fold wide characters without splitting the other headers.
    if width < sum(widths[:-1]) + 16 + 9:
        headers = ("ID", "STATE", "VERSION", "ENVIRONMENTS", "PROCESSES", "WORKSPACE")
        rows = [(row[0], row[1], row[2], row[5], row[6], row[-1]) for row in rows]
    print_table(headers, rows, width=width, right_align=("CPUS", "MEMORY", "ENVIRONMENTS", "PROCESSES", "UPTIME"),
                stack_below=sum(widths[:3]) + widths[5] + widths[6] + 10 + 9, status_colors=colors)
