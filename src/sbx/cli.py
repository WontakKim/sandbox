import argparse
from gettext import gettext
import json
import os
import shutil
import sys
from typing import Never, TextIO

from . import cache, cache_management
from .diagnostics import format_diagnostic, is_terminal as is_terminal_stream, write_stderr
from .host_cas import get_host_cas
from .image.definitions import load_workspace_definition, workspace_image_name
from .image.inventory import get_image_inventory
from .image.selection import build_selected_image, load_build_definition
from .workspace import persistent
from .workspace.inventory import list_processes, list_projects
from .workspace.launch import get_container, get_defaults, launch, prepare_container
from .workspace.verification import recheck_workspace, resolve_workspace
from .settings import BUILTIN_IMAGES, validate_user_name
from .state import get_private_root, state_lock
from .terminal import print_table
from .version import get_version


class ArgumentParser(argparse.ArgumentParser):
    # Python 3.14 argparse checks stdout even for stderr usage and honors FORCE_COLOR on pipes.
    def print_help(self, file: TextIO | None = None) -> None:
        self.color = is_terminal_stream(sys.stdout if file is None else file) and "NO_COLOR" not in os.environ
        super().print_help(file)

    def error(self, message: str) -> Never:
        stream = sys.stderr
        if stream is None:
            self.exit(2)
        self.color = False
        if is_terminal_stream(stream):
            detail = f"{format_diagnostic(message)}\n"
        else:
            detail = gettext("%(prog)s: error: %(message)s\n") % {"prog": self.prog, "message": message}
        write_stderr(self.format_usage() + detail)
        self.exit(2)


def parse_id_for_terminal(value: str) -> str:
    try:
        return persistent.parse_id(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def parse_port(value: str) -> int:
    if not (value.isascii() and value.isdecimal() and 1024 <= int(value) <= 65535):
        raise argparse.ArgumentTypeError("expected a TCP port from 1024 to 65535")
    return int(value)


def add_selection_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-config", dest="use_config", action="store_false",
                        help="skip configuration and automatic workspace image selection; disable trust_host_cas "
                             "(default: use eligible host roots for the guest and pinned agent downloads, "
                             "never as a secret for user recipes)")


def list_images(output_format: str = "table") -> int:
    is_terminal = output_format == "table" and sys.stdout.isatty()
    # Allow for a builtin name, "not built", "999.9 MB" and "59 minutes ago".
    show_metadata = is_terminal and shutil.get_terminal_size().columns >= 53
    rows, status = get_image_inventory(include_metadata=show_metadata)
    if output_format == "json":
        print(json.dumps([{"image": name, "source": source, "status": state} for name, source, state in rows]))
        return status
    headers = ("IMAGE", "SOURCE", "STATUS")
    if is_terminal:
        if show_metadata:
            headers += ("SIZE", "CREATED")
        print_table(headers, rows, right_align=("SIZE",), status_colors={
            "ready": "green", "not built": "dim", "building": "yellow", "outdated": "red", "unknown": "yellow",
        })
        return status
    rows.insert(0, headers)
    name_width = max(len(name) for name, _, _ in rows)
    source_width = max(len(source) for _, source, _ in rows)
    for name, source, state in rows:
        print(f"{name:<{name_width}}  {source:<{source_width}}  {state}")
    return status


def confirm_cache_prune(prepared: int, failed: int) -> None:
    if not is_terminal_stream(sys.stdin) or not is_terminal_stream(sys.stderr):
        raise SystemExit("sbx: cache removal requires input and stderr on a terminal")
    counts = []
    if prepared:
        counts.append(f"{prepared} prepared cache" + ("s" if prepared > 1 else ""))
    if failed:
        counts.append(f"{failed} failed preparation" + ("s" if failed > 1 else ""))
    prompt = (f"This will remove {' and '.join(counts)}.\n\n"
              "Images and workspace files will be kept. Running Workspaces will not stop.\n"
              "The next launch may take longer.\n\nRemove these caches? [y/N] ")
    if persistent.read_confirmation(prompt).lower() not in ("y\n", "yes\n"):
        raise SystemExit("sbx: cancelled")


def main() -> int:
    try:
        return _run()
    except SystemExit as error:
        if not isinstance(error.code, str) or not error.code.startswith("sbx: "):
            raise
        message = format_diagnostic(error)
        if message == error.code:
            raise
        raise SystemExit(message) from None


def _run() -> int:
    verb = sys.argv[1] if len(sys.argv) > 1 else None
    if verb == "cache":
        parser = ArgumentParser(prog="sbx cache", allow_abbrev=False, description="Manage prepared caches.")
        commands = parser.add_subparsers(dest="action", required=True)
        commands.add_parser("ls", allow_abbrev=False, help="list prepared caches", description=(
            "List prepared caches. Allocated space includes shared blocks. Exclusive space counts only "
            "unshared blocks. A question mark means the value is unknown."
        ))
        prune = commands.add_parser("prune", allow_abbrev=False, help="remove unused caches", description=(
            "Confirm removal of obsolete caches and failed preparations in a terminal. "
            "Apple Container must be running to verify that the caches are not in use."
        ))
        prune.add_argument("--all", action="store_true", help="include current prepared caches")
        args = parser.parse_args(sys.argv[2:])
        if args.action == "ls":
            return cache_management.list_caches()
        if not cache_management.prune_caches(args.all, confirm_cache_prune):
            write_stderr("No caches to remove.\n")
        return 0
    if verb == "images":
        parser = ArgumentParser(prog="sbx images", allow_abbrev=False, description=(
            "List builtin, global and current workspace images. Ready means the local :latest tag and "
            "immutable stage match the verified build. Changed inputs are outdated. Building marks an "
            "active build; unknown means the image could not be verified. This does not check disk caches."
        ))
        parser.add_argument("--format", choices=("table", "json"), default="table")
        return list_images(parser.parse_args(sys.argv[2:]).format)
    if verb in ("ls", "ps", "stop"):
        parser = ArgumentParser(
            prog=f"sbx {verb}", allow_abbrev=False,
            epilog=(
                "Use the ID from sbx ls. A short ID is the first 12 lowercase hexadecimal digits after sbx-p-. "
                "If another Workspace used those digits, use the full ID."
            ),
        )
        if verb == "ls":
            parser.add_argument("--running", dest="state", action="store_const", const="running",
                                help="show only running Workspaces")
            parser.description = (
                "List active Workspaces and those needing recovery. Specify an ID for Environments and ports. "
                "In tables, ? means unknown and - means not applicable. Use --format json for full IDs, "
                "bytes and seconds."
            )
        elif verb == "ps":
            parser.description = (
                "List recorded Processes across Workspaces or in one Workspace. "
                "'running' requires a live launcher and verified guest status. 'lost' means the launcher is gone, "
                "not that guest work ended. 'unknown' means activity is unconfirmed. "
                "TTY shows the Mac terminal name, ? if unknown or - if none. "
                "Process IDs are assigned by sbx, not host PIDs. Use --format json for full IDs."
            )
            parser.add_argument("--image", metavar="IMAGE", help="match the exact Image name")
        if verb in ("ls", "ps"):
            output = parser.add_mutually_exclusive_group()
            output.add_argument("-q", "--quiet", dest="format", action="store_const", const="quiet",
                                help="print only Workspace IDs" if verb == "ls" else "print only Process IDs")
            output.add_argument("--format", choices=("table", "json"))
            parser.set_defaults(format="table")
        parser.set_defaults(action=verb)
        if verb == "stop":
            parser.description = "Stop the current Workspace or select a target. Stopping discards guest changes."
            parser.add_argument("-w", "--workspace", metavar="DIRECTORY", help="select a workspace directory")
            parser.add_argument("-a", "--all", action="store_true", help="select all Workspaces")
            parser.add_argument(
                "-f", "--force", action="store_const", dest="action", const="force",
                help="confirm ending all Processes and their descendants or recover an interrupted run; "
                     "unsaved work may be lost",
            )
        parse_id = parse_id_for_terminal if is_terminal_stream(sys.stderr) else persistent.parse_id
        parser.add_argument("id", type=parse_id, metavar="ID", nargs="?")
        args = parser.parse_args(sys.argv[2:])
        if verb == "stop" and sum((args.all, args.id is not None, args.workspace is not None)) > 1:
            parser.error("specify at most one of ID, --workspace or --all")
    elif verb == "build":
        parser = ArgumentParser(
            prog="sbx build", allow_abbrev=False,
            description=(
                "Build .sbx/Containerfile in a trusted workspace, or specify a builtin or global image. "
                "Read ~/.sbx/config.yaml and ignore workspace settings and default_image."
            ),
        )
        parser.add_argument("image", nargs="?", metavar="IMAGE", help="builtin or trusted global image name")
        parser.add_argument("-w", "--workspace", metavar="DIRECTORY", help="workspace directory (default: .)")
        add_selection_options(parser)
        options = parser.parse_args(sys.argv[2:])
        image = options.image
        defaults = get_defaults(options.use_config, parser.error)
        if image is None or options.workspace is not None:
            directory = options.workspace if options.workspace is not None else "."
            workspace, identity = resolve_workspace(directory, parser.error)
        if image is None:
            image = workspace_image_name(workspace, identity.st_dev, identity.st_ino)
            try:
                definition = load_workspace_definition(workspace, identity)
            except (OSError, ValueError) as error:
                parser.error(f"cannot load .sbx/Containerfile: {error}")
            if definition is None:
                parser.error("no .sbx/Containerfile in the selected workspace; specify an image or use -w DIRECTORY")
        else:
            try:
                definition = load_build_definition(image)
            except (OSError, ValueError) as error:
                parser.error(f"cannot load user image {image!r}: {error}")
        try:
            host_cas = get_host_cas(defaults, options.use_config)
        except (OSError, ValueError) as error:
            parser.error(f"cannot load host CAs: {error}")
    else:
        is_shell = verb == "shell"
        parser = ArgumentParser(
            prog="sbx shell" if is_shell else "sbx", allow_abbrev=False,
            usage="%(prog)s [OPTIONS] [IMAGE] [-- ARGS...]",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            description=(
                "By default, sbx runs a foreground Process in the current directory (.).\n"
                "Use -w DIRECTORY to select another workspace. Options can come before\n"
                "or after the image name, but must precede --.\n\n"
                "sbx shell runs Bash instead of the image command as the same non-root\n"
                "user. Arguments after -- go to Bash with sbx shell and to the image\n"
                "command otherwise. Don't pass secrets: guest process listings can show arguments.\n\n"
                "By default, compatible Processes using the same Image in a Workspace\n"
                "share an Environment. Use -i for a private writable filesystem and home\n"
                "that later launches never reuse. Workspace files, localhost and approved\n"
                "mounts stay shared. When the last Process in an Environment exits, sbx\n"
                "discards changes inside that Environment.\n"
                "When the last Environment ends, the Workspace stops. Changes to mounted\n"
                "Mac files remain. Switching config modes requires a confirmed restart.\n"
                "Launches also check other Workspaces. If a run uses a different sbx version,\n"
                "save everyone's work before confirming shutdown. This ends all jobs in the\n"
                "listed Workspaces and discards changes inside their Environments.\n"
                "Guests can write to your checkout. sbx creates its top-level .sbx\n"
                "directory if missing. Only /workspace/.sbx is read-only, not nested copies.\n\n"
                "Launch only workspaces you trust. Review the selected workspace's\n"
                ".sbx/config.yaml first. It accepts the same settings as ~/.sbx/config.yaml\n"
                "and can override Mac defaults, choose the image, import Mac environment\n"
                "variables, forward your SSH agent, share Claude settings and writable\n"
                "history, and loosen outbound restrictions without separate approval.\n\n"
                "By default, share ~/.ssh/known_hosts read-only. Claude and Codex also get\n"
                "their instructions and skills, plus rules and agents for Claude, when present.\n"
                "In YAML, share: [~/notes] mounts a Mac file or directory read-only.\n"
                "With writable: true, guest edits change your Mac files.\n"
                "Guests can copy credentials from shared files. Share only what you trust.\n"
                "If you replace a shared file, directory, link or agent socket, review and\n"
                "approve the new source on restart or the next launch, even between runs.\n"
                "Use --no-config to skip both files, extra mounts, home directory shares,\n"
                "Git defaults and host trust, not the writable checkout.\n\n"
                "Processes share localhost and network settings until the Workspace stops. Omitted fields\n"
                "inherit Mac defaults. Use [] to clear a list. At startup, -f and -r\n"
                "replace the port list for their direction. Extra project ports and shares\n"
                "require approval in a Mac terminal at each Workspace start.\n"
                "When joining, omitted directions inherit the running ports. --no-config\n"
                "skips project and Mac defaults, including outbound rules, not flags.\n\n"
                "Review mount and network changes together in a Mac terminal. You can\n"
                "cancel (default), restart with fresh Environments, or continue with current\n"
                "settings only if existing host access is still valid and authorized.\n"
                "Confirming a restart [y/N] will end all Processes and their descendants.\n"
                "You can lose unsaved work even if the new Process fails to start.\n"
                "To keep command-line ports, repeat their flags on restart.\n\n"
                "Choose an image explicitly or review .sbx/Containerfile before launch.\n"
                "Without an image name, sbx automatically builds that recipe when needed.\n"
                "Otherwise sbx uses default_image from the workspace, then ~/.sbx/config.yaml,\n"
                "then managed Ubuntu. --no-config skips the workspace recipe and defaults."
            ),
            epilog=(
                "Commands:\n"
                "  sbx shell [IMAGE]      Run Bash in the selected Environment.\n"
                "  sbx images             List image sources and build status.\n"
                "  sbx cache ls           List prepared caches and storage usage.\n"
                "  sbx cache prune        Confirm removal of unused caches.\n"
                "  sbx build [IMAGE]      Build .sbx/Containerfile or a named builtin or global image.\n"
                "  sbx ls                 Show Workspaces and resources with short IDs\n"
                "                         when unique. Use sbx ls ID for Environments and ports.\n"
                "  sbx ps [ID]            Show Processes and Mac terminals across Workspaces or in one.\n"
                "  sbx stop [ID]          Stop an idle Workspace (default: current; -w selects another).\n"
                "  sbx stop -a            Stop all Workspaces if idle; -af asks once to end work.\n"
                "  sbx stop ID --force    Confirm ending all active Processes and their descendants.\n"
                "                         Also use -f or --force to recover after launcher loss.\n\n"
                "Examples:\n"
                "  sbx                    Run the default image in the current directory.\n"
                "  sbx claude -w project  Run Claude in the project directory.\n"
                "  sbx claude -- --help   Pass --help to Claude instead of sbx.\n"
                "  sbx shell claude -i -- -c 'git status'\n"
                "                         Run a command in a fresh Claude Environment.\n"
                "  sbx codex-java         Run your own image after sbx build codex-java.\n\n"
                "First-use builds need DNS and HTTP for Ubuntu, HTTPS for agent downloads."
            ),
        )
        parser.add_argument("-v", "--version", action="store_true", help="show the sbx version and exit")
        add_selection_options(parser)
        parser.add_argument("-i", "--isolated", action="store_true",
                            help="start a fresh Environment while sharing the workspace and localhost")
        parser.add_argument(
            "-f", "--forward", action="append", type=parse_port, metavar="PORT", default=[],
            help="serve a guest TCP port (1024–65535) on Mac 127.0.0.1; "
                 "any local client can connect; repeat for more ports",
        )
        parser.add_argument(
            "-r", "--reverse", action="append", type=parse_port, metavar="PORT", default=[],
            help="let any guest process reach a Mac 127.0.0.1 TCP port (1024–65535) via host.sbx, "
                 "even under outbound deny; repeat for more ports",
        )
        parser.add_argument(
            "-w", "--workspace", metavar="DIRECTORY", default=".",
            help="share the workspace read-write except for its top-level .sbx directory (default: .)",
        )
        parser.add_argument(
            "image", nargs="?", metavar="IMAGE",
            help=f"{', '.join(BUILTIN_IMAGES)} or a previously built global image",
        )
        args = sys.argv[2:] if is_shell else sys.argv[1:]
        separator = args.index("--") if "--" in args else len(args)
        guest_args = tuple(args[separator + 1:])
        options, extra = parser.parse_known_args(args[:separator])
        if options.version:
            print(f"sbx {get_version()}")
            return 0
        workspace_hint = "use -w/--workspace DIRECTORY to select a directory"
        if extra:
            guest_hint = "use -- before guest arguments"
            if extra[0].startswith("-"):
                parser.error(f"unrecognized option {extra[0].partition('=')[0]}; {guest_hint}")
            parser.error(f"expected at most one image; {workspace_hint}; {guest_hint}")
        if options.image is not None and options.image not in BUILTIN_IMAGES:
            try:
                validate_user_name(options.image)
            except ValueError as error:
                parser.error(f"{error}; {workspace_hint}")
        return launch(
            options.workspace, options.image, options.forward, options.reverse, guest_args=guest_args,
            is_shell=is_shell, is_isolated=options.isolated, use_config=options.use_config, on_error=parser.error,
        )

    get_private_root()
    container = get_container()
    try:
        if verb == "ls":
            return list_projects(container, args.format, args.id, args.state)
        if verb == "ps":
            return list_processes(container, args.format, args.id, args.image)
        if verb == "stop" and not args.all and not args.id:
            directory = args.workspace if args.workspace is not None else "."
            workspace, identity = resolve_workspace(directory, parser.error)
            key, _ = persistent.project_identity(workspace)
            with state_lock(key) as state:
                record = persistent.read_project(state, key)
                if not record:
                    persistent.reject_orphan(state, key)
                    write_stderr("No active Workspace here.\n")
                    return 0
                instance = record["instance"]
                if (instance["device"], instance["inode"]) != (identity.st_dev, identity.st_ino):
                    raise SystemExit("sbx: workspace directory changed; check sbx ls and stop by ID")

            def recheck() -> None:
                recheck_workspace(directory, workspace, identity, parser.error)

            prepare_container(container)
            return persistent.manage(container, args.action, instance["id"], before_stop=recheck)
        prepare_container(container)
        if verb == "stop":
            if args.all:
                return persistent.stop_all(container, force=args.action == "force")
            return persistent.manage(container, args.action, args.id)
        with state_lock("images") as state:
            base, selected = build_selected_image(container, state, image, definition, host_cas)
            try:
                cache.prepare_bundle(container, state, image, base, selected, host_cas,
                                     workspace=workspace if options.image is None else None)
            except (OSError, SystemExit) as error:
                message = "sbx: image build succeeded, but cache preparation failed"
                if isinstance(error, SystemExit) and isinstance(error.code, int):
                    write_stderr(message + "\n")
                    raise
                detail = str(error).removeprefix("sbx: ")
                raise SystemExit(f"{message}: {detail}") from None
        return 0
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
