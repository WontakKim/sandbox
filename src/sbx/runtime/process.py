import os
from pathlib import Path
import re
import signal
import subprocess
import termios
from uuid import uuid4

from ..diagnostics import write_diagnostic
from .git import EXEC_GIT, build_git_config


# Apple appends --env entries even when the image defines the same key.
# Replace them in Bash using positional parameters so no target shadows a local.
EXEC_ENVIRONMENT = r'''while [[ $1 != -- ]]; do
    [[ ${!2+x} ]] || exit 65
    export "$1=${!2}" || exit 66
    unset "$2" || exit 67
    shift 2
done
shift
exec -- "$@"'''


# Bash interprets, rewrites or refuses assignments to its special variables.
RESERVED_ENVIRONMENT_NAMES = {
    "HOME", "PATH", "SSH_AUTH_SOCK",
    "_", "BASH", "BASHOPTS", "BASHPID", "DIRSTACK", "ENV", "EPOCHREALTIME", "EPOCHSECONDS", "EUID",
    "FUNCNAME", "GROUPS", "HISTCMD", "HISTFILESIZE", "HISTSIZE", "IFS", "LINENO", "OLDPWD", "OPTIND",
    "PIPESTATUS", "PPID", "PWD", "RANDOM", "SECONDS", "SHELLOPTS", "SHLVL", "SRANDOM", "UID",
}


def validate_environment_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError("invalid environment variable name")
    if name.startswith(("SBX_", "BASH_")) or name in RESERVED_ENVIRONMENT_NAMES:
        raise ValueError(f"reserved environment variable: {name}")


def validate_environment(environment: dict[str, str]) -> None:
    for key, value in environment.items():
        validate_environment_name(key)
        if not isinstance(value, str) or re.search(r"[\x00\ud800-\udfff]", value):
            raise ValueError(f"invalid environment value for {key}: expected UTF-8 text without NUL")


def prepare_guest_exec(
    container: Path, name: str, prefix: list[str], command: list[str], *,
    environment: dict[str, str] | None = None, git_user: dict[str, str] | None = None,
) -> tuple[list, dict[str, str] | None]:
    command, carriers = prepare_command(command, environment=environment, git_user=git_user)
    flags = [part for key in carriers for part in ("--env", key)]
    args = [container, "exec", "-it", *flags, name, *prefix, *command]
    return args, {**os.environ, **carriers} if carriers else None


def prepare_command(
    command: list[str], *, environment: dict[str, str] | None = None, git_user: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    carriers = {}

    def forward(value: str) -> str:
        carrier = f"SBX_EXEC_{uuid4().hex}"
        carriers[carrier] = value
        return carrier

    bash = ["/bin/bash", "--noprofile", "--norc", "-p", "-c"]
    environment = environment or {}
    if (os.environ.get("TERM") not in (None, "", "dumb") and "NO_COLOR" not in os.environ
            and "NO_COLOR" not in environment and os.isatty(0) and os.isatty(1)):
        environment = {"TERM": "xterm-256color", **environment}
    if environment:
        validate_environment(environment)
        pairs = []
        for key, value in environment.items():
            pairs.extend([key, forward(value)])
        command = [*bash, EXEC_ENVIRONMENT, "environment", *pairs, "--", *command]
    if git_user and "GIT_CONFIG_SYSTEM" not in environment:
        command = [*bash, EXEC_GIT, "git", forward(build_git_config(git_user)), *command]
    return command, carriers


def check_status(status: int) -> None:
    if status:
        raise SystemExit(128 - status if status < 0 else status)


def on_termination(signum: int, frame) -> None:
    raise SystemExit(128 + signum)


def install_signal_handlers() -> None:
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, on_termination)


def read_terminal() -> tuple[list | None, bool]:
    try:
        terminal = termios.tcgetattr(0) if os.isatty(0) else None
        return terminal, os.get_blocking(0)
    except (termios.error, OSError) as error:
        raise SystemExit(f"sbx: cannot read terminal settings: {error}") from None


def restore_terminal(terminal: list | None, is_blocking: bool) -> bool:
    errors = []
    try:
        os.set_blocking(0, is_blocking)
    except OSError as error:
        errors.append(error)
    if terminal is not None:
        try:
            termios.tcsetattr(0, termios.TCSAFLUSH, terminal)
        except termios.error as error:
            errors.append(error)
    for error in errors:
        write_diagnostic(f"sbx: cannot restore terminal: {error}")
    return not errors


def run_interactive(
    command: list, workspace: Path, settings: tuple[list | None, bool], *, client_env: dict[str, str] | None = None,
) -> int:
    try:
        code = subprocess.run(command, cwd=workspace, env=client_env).returncode
    finally:
        is_restored = restore_terminal(*settings)
    if code < 0:
        raise SystemExit(128 - code)
    if code == 0 and not is_restored:
        return 1
    return code
