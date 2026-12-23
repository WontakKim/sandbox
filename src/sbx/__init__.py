import argparse
from contextlib import nullcontext, suppress
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
from uuid import uuid4

from . import persistent
from .build import build_image, check_status, current_image, load_builtin, verify_generation
from .definitions import list_images, load_definition
from .network import network_executable, start_network
from .profiles import Profile, capture_profile, list_profiles
from .publish import publish_ports
from .runtime import Instance, canonical_path, cleanup_disposable
from .session_client import read_terminal, restore_terminal
from .settings import BUILTIN_IMAGES, MANAGEMENT_VERBS, load_defaults, validate_user_name
from .state import state_lock
from .trust import build_variant, current_variant, missing_build, resolve_generation


def prepare_runtime(container: Path) -> None:
    status = subprocess.run(
        [container, "system", "status", "--format", "json"], stdout=subprocess.PIPE
    )
    try:
        info = json.loads(status.stdout)
    except ValueError:
        raise SystemExit("sbx: cannot read `container system status --format json`") from None

    match status.returncode, info:
        case 1, {"status": "unregistered" | "not running"}:
            command = ["start", "--enable-kernel-install"]
        case 0, {"status": "running", "paths": {"appRoot": str(root)}} if root.startswith("/"):
            # Container 1.8 has no kernel query; KernelService checks this default symlink.
            if (Path(root) / "kernels/default.kernel-arm64").exists():
                return
            command = ["kernel", "set", "--recommended"]
        case _:
            raise SystemExit("sbx: unexpected `container system status`; check Apple Container version")

    result = subprocess.run([container, "system", *command])
    if result.returncode:
        raise SystemExit(result.returncode)


def on_termination(signum: int, frame) -> None:
    raise SystemExit(128 + signum)


def run_interactive(command: list, workspace: Path, settings: tuple[list | None, bool]) -> int:
    try:
        code = subprocess.run(command, cwd=workspace).returncode
    finally:
        is_restored = restore_terminal(*settings)
    if code < 0:
        raise SystemExit(128 - code)
    if code == 0 and not is_restored:
        return 1
    return code


def contains_directory(root: os.stat_result, directory: Path) -> bool:
    return any(os.path.samestat(root, path.stat()) for path in (directory, *directory.parents))


def resolve_workspace(directory: str, parser: argparse.ArgumentParser) -> tuple[Path, os.stat_result]:
    try:
        workspace = Path(directory).expanduser().resolve(strict=True)
        identity = workspace.stat()
        if not directory or not stat.S_ISDIR(identity.st_mode):
            parser.error(f"not a directory: {directory!r}")
        if not os.access(workspace, os.X_OK):
            parser.error(f"cannot enter directory: {directory!r}")

        workspace = canonical_path(workspace)
        home = Path.home().resolve(strict=True)
        private_root = None
        with suppress(FileNotFoundError):
            private_root = (home / ".sandbox").lstat()
        if private_root and stat.S_ISLNK(private_root.st_mode):
            parser.error("~/.sandbox must not be a symbolic link")
        if contains_directory(identity, home) or (
            private_root and contains_directory(private_root, workspace)
        ):
            parser.error("choose a directory that does not overlap ~/.sandbox")
    except (OSError, RuntimeError) as error:
        parser.error(f"cannot resolve directory: {error}")
    return workspace, identity


def recheck_workspace(directory: str, workspace: Path, identity: os.stat_result, parser: argparse.ArgumentParser) -> None:
    current, current_identity = resolve_workspace(directory, parser)
    if current != workspace or not os.path.samestat(identity, current_identity):
        parser.error("workspace directory changed during setup")


def parse_port(value: str) -> int:
    if not (value.isascii() and value.isdecimal() and 1024 <= int(value) <= 65535):
        raise argparse.ArgumentTypeError("expected a TCP port from 1024 to 65535")
    return int(value)


def add_profile_options(parser: argparse.ArgumentParser) -> None:
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "-p", "--profile", action="append",
        help="use a separate image with these CAs; if the selected claude or codex image is missing, "
             "also trust them for its pinned HTTPS download, never for parents or user recipes",
    )
    selection.add_argument("--no-profile", dest="profile", action="append_const", const=None,
                           help="clear default_profile from ~/.sandbox/config.toml for this command")


def resolve_selection(
    parser: argparse.ArgumentParser, options: argparse.Namespace, workspace: Path | None = None,
) -> tuple[str | None, Profile | None]:
    if options.profile and len(options.profile) > 1:
        parser.error("specify a profile option only once")
    try:
        defaults = load_defaults()
    except (OSError, ValueError) as error:
        parser.error(f"cannot load ~/.sandbox/config.toml: {error}")
    profile_name = options.profile[0] if options.profile else defaults.get("default_profile")
    image = options.image if options.image is not None else defaults.get("default_image")
    if profile_name is None:
        return image, None
    if image is None:
        image = "ubuntu"
    try:
        return image, capture_profile(profile_name)
    except (OSError, ValueError) as error:
        if workspace is not None and not options.ephemeral:
            instance = persistent.retained_instance(image, workspace, profile_name)
            if instance:
                raise persistent.stale_trust(instance) from None
        parser.error(f"cannot load profile {profile_name!r}: {error}")


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in ("images", "profiles"):
        parser = argparse.ArgumentParser(prog=f"sbx {sys.argv[1]}")
        if sys.argv[1] == "images":
            parser.description = (
                "List ordinary images. 'built' means the local sbx/<name>:latest tag exists, not that it can launch. "
                "An absent tag is 'missing' for a recorded build or 'not built' otherwise. "
                "'pending' means publication or use as a parent is unconfirmed. 'unknown' means the check failed."
            )
        parser.parse_args(sys.argv[2:])
        if sys.argv[1] == "images":
            return list_images()
        try:
            names = list_profiles()
        except (OSError, ValueError) as error:
            parser.error(f"cannot list profiles: {error}")
        for name in names:
            print(name)
        return 0

    verb = sys.argv[1] if len(sys.argv) > 1 else None
    if verb in ("ls", "stop", "rm"):
        parser = argparse.ArgumentParser(prog=f"sbx {verb}", allow_abbrev=False)
        if verb == "stop":
            parser.add_argument("--recover", action="store_true", help="confirm stopping uncertain sessions")
        if verb != "ls":
            parser.add_argument("id", type=persistent.parse_id, metavar="ID")
        args = parser.parse_args(sys.argv[2:])
    elif verb == "build":
        parser = argparse.ArgumentParser(
            prog="sbx build", allow_abbrev=False,
            description="Build the named image. A selected CA profile reuses the ordinary build if available.",
        )
        parser.add_argument("image", help="packaged or trusted local image name")
        add_profile_options(parser)
        options = parser.parse_args(sys.argv[2:])
        image, profile = resolve_selection(parser, options)
        try:
            definition = load_builtin(image) if image in BUILTIN_IMAGES else load_definition(image)
        except (OSError, ValueError) as error:
            parser.error(f"cannot load user image {image!r}: {error}")
    else:
        parser = argparse.ArgumentParser(
            prog="sbx", allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            description=(
                "sbx DIRECTORY is now persistent by default. With no configuration it means\n"
                "sbx ubuntu DIRECTORY. The last confirmed exit stops the VM, but its disk\n"
                "can retain credentials. All modes share your writable checkout.\n\n"
                "Command-line choices override default_image and default_profile.\n"
                "A profile without an image selects managed Ubuntu."
            ),
            epilog=(
                "First-use builds need DNS and HTTP for Ubuntu, HTTPS for agent downloads.\n"
                "  sbx images             List image sources and local tag status.\n"
                "  sbx profiles           List local CA profiles.\n"
                "  sbx build IMAGE        Build a packaged or trusted user image.\n"
                "  sbx codex-java .       Example after building your own codex-java image.\n\n"
                "Persistent disks:\n"
                "  sbx ls                 Show exact IDs and session counts or unknown.\n"
                "  sbx stop ID            Stop an idle VM and keep its disk.\n"
                "  sbx stop --recover ID  Recover after launcher loss; may kill unseen jobs.\n"
                "  sbx rm ID              Permanently discard a stopped disk."
            ),
        )
        add_profile_options(parser)
        parser.add_argument(
            "--ephemeral", action="count", default=0,
            help="use a disposable VM; stock Ubuntu Bash only when no image or profile is selected",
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
        workspace, identity = resolve_workspace(directory, parser)
        image, profile = resolve_selection(parser, options, workspace)
        if image is None and not options.ephemeral:
            image = "ubuntu"
        if image is not None and image not in BUILTIN_IMAGES:
            try:
                validate_user_name(image)
                if not (Path.home() / ".sandbox/state" / f"image-{image}.json").is_file():
                    name = profile.name if profile else None
                    if options.ephemeral or persistent.retained_instance(image, workspace, name) is None:
                        parser.error(missing_build(image, profile))
            except (OSError, ValueError) as error:
                parser.error(f"cannot select user image {image!r}: {error}")

    executable = shutil.which("container")
    if not executable:
        raise SystemExit("sbx: install Apple Container: https://github.com/apple/container/releases")
    container = Path(executable).absolute()
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, on_termination)
    instance = None
    helper = None
    try:
        if verb == "ls":
            return persistent.list_projects(container)
        with state_lock("startup"):
            prepare_runtime(container)
        if verb in ("stop", "rm"):
            action = "recover" if verb == "stop" and args.recover else verb
            return persistent.manage(container, action, args.id)
        if verb == "build":
            with state_lock("images") as state:
                if profile is None:
                    build_image(container, state, image, definition)
                else:
                    base = current_image(container, state, image)
                    if base is None:
                        base = build_image(container, state, image, definition, download_profile=profile)
                    build_variant(container, state, image, base, profile)
            return 0
        if not options.ephemeral:
            def checked_workspace() -> Path:
                recheck_workspace(directory, workspace, identity, parser)
                return workspace

            return persistent.launch(container, image, profile, identity, checked_workspace, options.publish)
        terminal = read_terminal()
        network = network_executable()
        generation = None
        with state_lock("images") if image else nullcontext() as state:
            if image:
                selection = resolve_generation(container, state, image, profile)
                if selection is None:
                    parser.error(missing_build(image, profile))
                base, generation = selection
            recheck_workspace(directory, workspace, identity, parser)
            instance = Instance(f"sbx-{uuid4().hex}", uuid4().hex, workspace, generation)
            instance.create(container)
            if image:
                if profile is None:
                    verify_generation(container, image, base)
                elif current_variant(container, state, image, base, profile) != generation:
                    raise SystemExit("sbx: trust generation changed during creation")

        def check_admission() -> None:
            recheck_workspace(directory, workspace, identity, parser)
            if profile is None:
                return
            try:
                current = capture_profile(profile.name)
            except (OSError, ValueError) as error:
                parser.error(f"cannot recheck profile for {instance.name}: {error}")
            if current.fingerprint != profile.fingerprint:
                parser.error(f"profile changed for {instance.name}; check the profile and retry")

        check_admission()
        result = subprocess.run([container, "start", instance.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        check_status(result.returncode)
        if instance.inspect(container, for_launch=True) != "running":
            raise SystemExit(f"sbx: expected a running container {instance.name}")
        helper = start_network(network, container, instance.name)
        check_admission()
        if helper.poll() is not None:
            raise SystemExit(f"sbx: network unavailable for {instance.name}")
        command = [container, "exec", "-it", instance.name, "/usr/bin/setpriv"]
        if generation is None:
            command.append("--bounding-set=-net_admin")
        guest = generation["identity"]["command"] if generation else ["/bin/bash"]
        with publish_ports(container, instance.name, options.publish):
            status = run_interactive([*command, "--no-new-privs", "--", *guest], workspace, terminal)
    except OSError as error:
        raise SystemExit(f"sbx: cannot launch container: {error}") from None
    finally:
        if instance is not None:
            cleaned = cleanup_disposable(container, instance)
            if not cleaned and helper is not None:
                helper.kill()
                helper.wait()
    return status or int(not cleaned)
