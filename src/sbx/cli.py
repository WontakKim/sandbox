import argparse
from gettext import gettext
import json
import os
import shutil
import sys
from typing import Never, TextIO

from .diagnostics import format_diagnostic, is_terminal as is_terminal_stream, write_stderr
from .host_cas import get_host_cas
from .image.definitions import load_workspace_definition, workspace_image_name
from .image.inventory import get_image_inventory
from .image.selection import build_selected_image, load_build_definition
from .workspace import persistent
from .workspace.inventory import list_processes, list_projects
from .workspace.launch import get_container, get_defaults, launch, prepare_container
from .workspace.verification import resolve_workspace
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
    if verb == "images":
        parser = ArgumentParser(prog="sbx images", allow_abbrev=False, description=(
            "List builtin, global and current workspace images. Ready means the local :latest tag and "
            "immutable stage match the verified build. Changed inputs are outdated. Building marks an "
            "active build; unknown means the image could not be verified. This does not check disk caches."
        ))
        parser.add_argument("--format", choices=("table", "json"), default="table")
        return list_images(parser.parse_args(sys.argv[2:]).format)
    if verb in ("ls", "ps", "stop", "rm"):
        parser = ArgumentParser(
            prog=f"sbx {verb}", allow_abbrev=False,
            epilog=(
                "Use the ID from sbx ls. A short ID is the first 12 lowercase hexadecimal digits after sbx-p-. "
                "If another disk shares those digits, even a removed disk, use the full ID."
            ),
        )
        if verb == "ls":
            states = parser.add_mutually_exclusive_group()
            for state in ("running", "stopped"):
                states.add_argument(f"--{state}", dest="state", action="store_const", const=state,
                                    help=f"show only {state} Workspaces")
            parser.description = (
                "List persistent Workspace VMs, allocated resources and Process counts. "
                "Specify an ID to inspect retained Image and config slots. "
                "In tables, ? means unknown and - means not applicable. "
                "Use --format json for full IDs, bytes and seconds."
            )
        elif verb == "ps":
            parser.description = (
                "List recorded Processes across persistent Workspaces or in one Workspace. "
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
            parser.description = "Specify ID or --all. Stop idle Workspace VMs and keep their guest disks."
            parser.add_argument("-a", "--all", action="store_true", help="select all persistent Workspaces")
            parser.add_argument(
                "-f", "--force", action="store_const", dest="action", const="force",
                help="confirm ending all Processes and their descendants or recover an interrupted run; "
                     "unsaved work may be lost",
            )
        elif verb == "rm":
            parser.description = (
                "Type the exact ID you supplied to permanently delete a stopped disk and all its Snapshots."
            )
        parse_id = parse_id_for_terminal if is_terminal_stream(sys.stderr) else persistent.parse_id
        parser.add_argument("id", type=parse_id, metavar="ID", nargs=None if verb == "rm" else "?")
        args = parser.parse_args(sys.argv[2:])
        if verb == "stop" and args.all == bool(args.id):
            parser.error("specify either ID or --all")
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
        parser = ArgumentParser(
            prog="sbx", usage="%(prog)s [OPTIONS] [IMAGE] [-- ARGS...]", allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            description=(
                "By default, sbx runs a foreground Process in the current directory (.).\n"
                "Use -w DIRECTORY to select another workspace. Options can come before\n"
                "or after the image name, but must precede --.\n\n"
                "sbx appends each argument after -- to the image command for this\n"
                "Process only. Don't pass secrets: guest process listings can show arguments.\n\n"
                "All Images in a persistent Workspace share one VM and one disk. Each\n"
                "Image and config mode has its own pinned writable Snapshot. Processes\n"
                "of the same Image share a Container. The last Process stops that\n"
                "Container. The last Container stops the VM. The disk can retain credentials.\n"
                "Switching config modes on a running VM requires a confirmed restart.\n"
                "Persistent launches also check other Workspaces. If a run uses a\n"
                "different sbx version, save everyone's work before confirming shutdown.\n"
                "Stopping the listed VMs ends all jobs but keeps their disks.\n"
                "All modes share your writable checkout. sbx creates its top-level .sbx\n"
                "directory if missing. Only /workspace/.sbx is read-only, not nested copies.\n\n"
                "Launch only workspaces you trust. Review the selected workspace's\n"
                ".sbx/config.yaml first. It accepts the same settings as ~/.sbx/config.yaml\n"
                "and can override Mac defaults, choose the image, import Mac environment\n"
                "variables, forward your SSH agent, share Claude settings and writable\n"
                "history, and loosen outbound restrictions without separate approval.\n\n"
                "By default, share ~/.ssh/known_hosts read-only. Claude and Codex also get\n"
                "their instructions and skills, plus rules and agents for Claude, when present.\n"
                "In YAML, share: [~/notes] mounts a Mac file or directory read-only.\n"
                "With writable: true, guest edits change your Mac files even with -e.\n"
                "With the VM stopped, you can change shares and keep the same disk.\n"
                "If you replace a shared file, directory, link or agent socket on a\n"
                "persistent disk, approve the new source in a Mac terminal when you\n"
                "restart the VM or reopen the stopped disk.\n"
                "Use --no-config to skip both files, extra mounts, home directory shares,\n"
                "Git defaults and host trust, not the writable checkout.\n\n"
                "Processes share localhost and network settings until the VM stops. Omitted fields\n"
                "inherit Mac defaults. Use [] to clear a list. At startup, -f and -r\n"
                "replace the port list for their direction. Extra project ports and shares\n"
                "require approval in a Mac terminal at each VM start.\n"
                "When joining, omitted directions inherit the running ports. --no-config\n"
                "skips project and Mac defaults, including outbound rules, not flags.\n\n"
                "Review mount and network changes together in a Mac terminal. You can\n"
                "cancel (default), restart on the same disk, or continue with current\n"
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
                "  sbx images             List image sources and build status.\n"
                "  sbx build [IMAGE]      Build .sbx/Containerfile or a named builtin or global image.\n"
                "  sbx ls                 Show Workspace VMs and resources with short IDs\n"
                "                         when unique. Use sbx ls ID for retained slots.\n"
                "  sbx ps [ID]            Show Processes and Mac terminals across Workspaces or in one.\n"
                "  sbx stop ID            Stop an idle VM and keep its disk.\n"
                "  sbx stop -a            Stop all persistent VMs if idle; -af asks once to end work.\n"
                "  sbx stop ID --force    Confirm ending all active Processes and their descendants.\n"
                "                         Also use -f or --force to recover after launcher loss.\n"
                "  sbx rm ID              Delete a stopped disk and all its Snapshots.\n\n"
                "Examples:\n"
                "  sbx -e                 Open a disposable VM in the current directory.\n"
                "  sbx claude -w project  Run Claude in the project directory.\n"
                "  sbx claude -- --help   Pass --help to Claude instead of sbx.\n"
                "  sbx codex-java         Run your own image after sbx build codex-java.\n\n"
                "First-use builds need DNS and HTTP for Ubuntu, HTTPS for agent downloads."
            ),
        )
        parser.add_argument("-v", "--version", action="store_true", help="show the sbx version and exit")
        add_selection_options(parser)
        parser.add_argument(
            "--ephemeral", "-e", action="count", default=0,
            help="use a disposable VM with the same image selection as a persistent launch",
        )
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
        args = sys.argv[1:]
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
        if options.ephemeral > 1:
            parser.error("specify --ephemeral only once")
        if options.image is not None and options.image not in BUILTIN_IMAGES:
            try:
                validate_user_name(options.image)
            except ValueError as error:
                parser.error(f"{error}; {workspace_hint}")
        return launch(
            options.workspace, options.image, options.forward, options.reverse, guest_args=guest_args,
            is_ephemeral=bool(options.ephemeral), use_config=options.use_config, on_error=parser.error,
        )

    get_private_root()
    container = get_container()
    try:
        if verb == "ls":
            return list_projects(container, args.format, args.id, args.state)
        if verb == "ps":
            return list_processes(container, args.format, args.id, args.image)
        prepare_container(container)
        if verb == "stop" and args.all:
            return persistent.stop_all(container, force=args.action == "force")
        if verb in ("stop", "rm"):
            return persistent.manage(container, args.action, args.id)
        with state_lock("images") as state:
            build_selected_image(container, state, image, definition, host_cas)
        return 0
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
