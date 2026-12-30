from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys

from rich.cells import cell_len

from ..diagnostics import write_diagnostic
from ..host_cas import get_host_cas
from ..image.generations import has_image_update
from ..image.trust import has_variant_update
from ..settings import load_defaults, load_project_defaults, merge_launch_defaults
from ..state import get_entry_info, state_lock
from ..terminal import escape_controls, print_table
from .persistent import (
    PROJECT_COLORS, Run, display_workspace, group_reserved_ids, has_live_owners, inspect, lock_disk, project_index,
    read_project, resolve_id, trust_mode,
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


def inspect_project(container: Path, state: int, key: str, record: dict, display_id: str) -> tuple[dict, int]:
    instance = record["instance"]
    name = instance["id"]
    pending = record["intent"] and record["intent"]["operation"]
    if not pending and any("clean" in owner for owner in record["processes"].values()):
        pending = "clean"
    row = {
        "id": name, **instance["project"], "state": "unresolved-" + pending if pending else "unknown",
        "cpus": None, "memory_bytes": None, "disk_bytes": None, "processes": None, "uptime_seconds": None,
    }
    if pending:
        return row, 0
    try:
        if get_entry_info(name + ".ext4", dir_fd=state) is None:
            row["state"] = "missing"
            raise SystemExit(f"sbx: missing sandbox disk {name}")
        with lock_disk(state, record) as fd:
            row["disk_bytes"] = os.fstat(fd).st_blocks * 512
            if not record["run_id"]:
                row["state"] = inspect(container, record)
                row["processes"] = 0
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
                if has_live_owners(state, record):
                    row["processes"] = len(record["processes"])
    except (SystemExit, OSError) as error:
        report_error(error)
        return row, 1
    return row, 0


def inspect_slots(state: int, record: dict, row: dict) -> int:
    result = 0
    slots = record["slots"]
    trust = current_trust(record["instance"]) if any(data["use_config"] for data in slots.values()) else None
    row["slots"] = []
    for slot, data in slots.items():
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
        row["slots"].append({"image": image, "trust": trust_mode(data), "notes": notes, "processes": count})
    return result


def get_projects(container: Path, requested: str | None) -> tuple[list[tuple[str, dict]], int]:
    try:
        with state_lock("startup", wait=False) as state:
            if requested:
                target, index = project_index(state, requested)
                keys = [index["key"]]
            else:
                keys = sorted(path[:-5] for path in os.listdir(state)
                              if path.startswith("project-") and path.endswith(".json"))
            reservations = group_reserved_ids(state)
    except (SystemExit, OSError) as error:
        report_error(error)
        return [], 1

    rows = []
    result = 0
    for key in keys:
        try:
            with state_lock(key, wait=False) as state:
                record = read_project(state, key)
                if requested and (not record or record["instance"]["id"] != target
                                  or record["instance"]["token"] != index.get("token")
                                  or resolve_id(state, requested) != target):
                    raise SystemExit(f"sbx: stale persistent ID {target}")
                if not record:
                    continue
                name = record["instance"]["id"]
                short = name[6:18]
                display_id = short if reservations.get(short) == [name] else name
                row, status = inspect_project(container, state, key, record, display_id)
                result |= status
                if requested:
                    result |= inspect_slots(state, record, row)
                rows.append((display_id, row))
        except (SystemExit, OSError) as error:
            report_error(error)
            result = 1
    return rows, result


def list_projects(container: Path, output_format: str, requested: str | None, state_filter: str | None) -> int:
    projects, result = get_projects(container, requested)
    if state_filter:
        projects = [(name, row) for name, row in projects if row["state"] == state_filter]
    if output_format == "quiet":
        for name, _ in projects:
            print(name)
    elif output_format == "json":
        rows = [row for _, row in projects]
        if requested:
            print(json.dumps(rows[0] if rows else None))
        else:
            print(json.dumps(rows))
    elif projects:
        print_projects(projects, details=bool(requested))
    return result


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
    headers = ("ID", "STATE", "CPUS", "MEMORY", "DISK", "PROCESSES", "UPTIME", "WORKSPACE")
    rows = []
    colors = PROJECT_COLORS.copy()
    for name, project in projects:
        status = project["state"]
        if status.startswith("unresolved-"):
            colors[status] = "yellow"
        inactive = status in ("stopped", "stale")
        rows.append((name, status,
                     "-" if inactive else str(project["cpus"] or "?"),
                     "-" if inactive else format_bytes(project["memory_bytes"]), format_bytes(project["disk_bytes"]),
                     str(project["processes"]) if project["processes"] is not None else "?",
                     "-" if inactive else format_uptime(project["uptime_seconds"]),
                     display_workspace(project["workspace"])))
    widths = [max(cell_len(escape_controls(value)) for value in column) for column in zip(headers, *rows)]
    width = shutil.get_terminal_size().columns if sys.stdout.isatty() else sum(widths) + len(headers) + 10
    if details:
        print_table(headers, rows, width=width, stack_below=width + 1, status_colors=colors)
        slots = [(slot["image"], slot["trust"], str(slot["processes"]) if slot["processes"] is not None else "?",
                  " ".join(slot["notes"]) or "-") for slot in projects[0][1]["slots"]]
        if slots:
            print()
            print_table(("IMAGE", "TRUST", "PROCESSES", "NOTES"), slots, width=width, stack_below=48,
                        right_align=("PROCESSES",), status_colors=colors)
        return
    # Allow two cells between columns and one spare cell beside WORKSPACE
    # so Rich can fold wide characters without splitting the other headers.
    if width < sum(widths[:-1]) + 14 + 9:
        headers = ("ID", "STATE", "PROCESSES", "WORKSPACE")
        rows = [(row[0], row[1], row[5], row[-1]) for row in rows]
    print_table(headers, rows, width=width, right_align=("CPUS", "MEMORY", "DISK", "PROCESSES", "UPTIME"),
                stack_below=widths[0] + widths[1] + widths[5] + 6 + 9, status_colors=colors)
