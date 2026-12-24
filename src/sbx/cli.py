import argparse
from gettext import gettext
import os
import shutil
import sys
from typing import Never, TextIO

from .diagnostics import format_diagnostic, is_terminal as is_terminal_stream, write_diagnostic, write_stderr
from .image.inventory import get_image_inventory
from .image.selection import build_selected_image, load_build_definition
from .profiles import get_profile_inventory
from .session import persistent
from .session.launch import get_container, launch, resolve_selection
from .settings import MANAGEMENT_VERBS
from .state import state_lock
from .terminal import print_table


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
                        help="ignore ~/.sandbox/config.yaml and legacy config.toml; cannot be used with --profile")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "-p", "--profile", action="append",
        help="use a separate image with these CAs; trust them for the pinned HTTPS download only on the "
             "first ordinary build of a directly selected claude or codex image, never for parents or user recipes",
    )
    selection.add_argument("--no-profile", dest="profile", action="append_const", const=None,
                           help="use the ordinary image without a CA profile (default)")


def list_images() -> int:
    is_terminal = sys.stdout.isatty()
    # Allow for a packaged name, "not built", "999.9 MB" and "59 minutes ago".
    show_metadata = is_terminal and shutil.get_terminal_size().columns >= 53
    rows, status = get_image_inventory(include_metadata=show_metadata)
    headers = ("NAME", "SOURCE", "STATUS")
    if is_terminal:
        if show_metadata:
            headers += ("SIZE", "CREATED")
        print_table(headers, rows, right_align=("SIZE",), status_colors={
            "built": "green", "not built": "dim", "pending": "yellow", "missing": "red", "unknown": "yellow",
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
    if len(sys.argv) > 1 and sys.argv[1] in ("images", "profiles"):
        parser = ArgumentParser(prog=f"sbx {sys.argv[1]}")
        if sys.argv[1] == "images":
            parser.description = (
                "List ordinary images. 'built' means the local sbx/<name>:latest tag exists, not that it can launch. "
                "An absent tag is 'missing' for a recorded build or 'not built' otherwise. "
                "'pending' means publication or use as a parent is unconfirmed. 'unknown' means the check failed."
            )
        else:
            parser.description = (
                "Check local CA profiles. A terminal shows certificate counts and validation status. "
                "Redirected output lists one name per line only if all profiles pass."
            )
        parser.parse_args(sys.argv[2:])
        if sys.argv[1] == "images":
            return list_images()
        is_terminal = sys.stdout.isatty()
        try:
            rows, warnings = get_profile_inventory(include_invalid=is_terminal)
        except (OSError, ValueError) as error:
            message = str(error)
            if is_terminal or is_terminal_stream(sys.stderr):
                from .terminal import escape_controls

                message = escape_controls(message)
            parser.error(f"cannot list profiles: {message}")
        if not is_terminal:
            for name, _, _ in rows:
                print(name)
            return 0
        print_table(("NAME", "CERTS", "STATUS"), rows, right_align=("CERTS",), status_colors={
            "valid": "green", "invalid": "red",
        })
        for warning in warnings:
            write_diagnostic(f"sbx: WARNING: {warning}", is_warning=True)
        return 2 if warnings else 0

    verb = sys.argv[1] if len(sys.argv) > 1 else None
    if verb in ("ls", "stop", "rm"):
        parser = ArgumentParser(
            prog=f"sbx {verb}", allow_abbrev=False,
            epilog=(
                "Use the ID from sbx ls. A short ID is the first 12 lowercase hexadecimal digits after sbx-p-. "
                "If another disk shares those digits, even a removed disk, use the full ID. "
                "Confirmation always requires the full ID."
            ),
        )
        if verb == "ls":
            parser.description = "List persistent sandboxes. On a terminal, ? means the session count is uncertain."
        if verb == "stop":
            parser.add_argument("--recover", action="store_true", help="confirm stopping uncertain sessions")
        if verb != "ls":
            parse_id = parse_id_for_terminal if is_terminal_stream(sys.stderr) else persistent.parse_id
            parser.add_argument("id", type=parse_id, metavar="ID")
        args = parser.parse_args(sys.argv[2:])
    elif verb == "build":
        parser = ArgumentParser(
            prog="sbx build", allow_abbrev=False,
            description="Build the named image, not default_image. A selected CA profile reuses the ordinary build if available.",
        )
        parser.add_argument("image", help="packaged or trusted local image name")
        add_selection_options(parser)
        options = parser.parse_args(sys.argv[2:])
        image, profile = resolve_selection(options.image, options.profile, parser.error, use_config=options.use_config)
        try:
            definition = load_build_definition(image)
        except (OSError, ValueError) as error:
            parser.error(f"cannot load user image {image!r}: {error}")
    else:
        parser = ArgumentParser(
            prog="sbx", allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            description=(
                "sbx DIRECTORY is now persistent by default. With no configuration it means\n"
                "sbx ubuntu DIRECTORY. The last confirmed exit stops the VM, but its disk\n"
                "can retain credentials. All modes share your writable checkout.\n\n"
                "A command-line image overrides default_image. If neither is set,\n"
                "both launch modes use managed Ubuntu."
            ),
            epilog=(
                "Commands:\n"
                "  sbx images             List image sources and local tag status.\n"
                "  sbx profiles           List local CA profiles.\n"
                "  sbx build IMAGE        Build a packaged or trusted user image.\n"
                "  sbx ls                 Show IDs and session counts. Terminals show short IDs\n"
                "                         when unique; redirected output always uses full IDs.\n"
                "  sbx stop ID            Stop an idle VM and keep its disk.\n"
                "  sbx stop --recover ID  Recover after launcher loss; may kill unseen jobs.\n"
                "  sbx rm ID              Permanently discard a stopped disk.\n\n"
                "Examples:\n"
                "  sbx -e .               Open a disposable VM in the current directory.\n"
                "  sbx codex-java .       Run your own image after sbx build codex-java.\n\n"
                "First-use builds need DNS and HTTP for Ubuntu, HTTPS for agent downloads."
            ),
        )
        add_selection_options(parser)
        parser.add_argument(
            "--ephemeral", "-e", action="count", default=0,
            help="use a disposable VM with the same image selection as a persistent launch",
        )
        parser.add_argument(
            "--publish", action="append", type=parse_port, metavar="PORT", default=[],
            help="serve a guest TCP port (1024–65535) on 127.0.0.1 until this terminal exits; "
                 "any local client can connect; repeat for more ports",
        )
        parser.add_argument("image", nargs="?", help="ubuntu, claude, codex or a previously built user image")
        parser.add_argument("directory")
        args = sys.argv[1:]
        # Python 3.11's intermixed parser drops -- before the first positional.
        if "--" in args:
            start = args.index("--") + 1
            args[start:] = [f"./{arg}" if arg.startswith("-") else arg for arg in args[start:]]
        options = parser.parse_intermixed_args(args)
        if options.ephemeral > 1:
            parser.error("specify --ephemeral only once")
        directory = options.directory
        if options.image is None and directory in MANAGEMENT_VERBS and sys.argv[-2:] != ["--", directory]:
            parser.error(f"reserved command: {directory}; use ./{directory} for a directory")
        return launch(
            directory, options.image, options.profile, options.publish,
            is_ephemeral=bool(options.ephemeral), use_config=options.use_config, on_error=parser.error,
        )

    container = get_container(should_prepare=verb != "ls")
    try:
        if verb == "ls":
            return persistent.list_projects(container)
        if verb in ("stop", "rm"):
            action = "recover" if verb == "stop" and args.recover else verb
            return persistent.manage(container, action, args.id)
        with state_lock("images") as state:
            build_selected_image(container, state, image, definition, profile)
        return 0
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
