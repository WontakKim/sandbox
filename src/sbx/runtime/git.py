import os
import re
import subprocess

from ..diagnostics import write_diagnostic


SYSTEM_CONFIG = "/etc/gitconfig"

# Keep the command in the foreground and the forwarded values out of cleanup utilities.
EXEC_GIT = r'''[[ ${!1+x} ]] || exit 65
if [[ ${GIT_CONFIG_SYSTEM+x} ]]; then
    unset "$1" || exit 67
    shift
    exec -- "$@"
fi
GIT_CONFIG_SYSTEM=$(unset "${!SBX_EXEC_@}" && /usr/bin/mktemp /tmp/sbx-git.XXXXXXXXXX) || exit 68
trap 'unset "${!SBX_EXEC_@}"; /bin/rm -f -- "$GIT_CONFIG_SYSTEM"' EXIT
printf '%s' "${!1}" > "$GIT_CONFIG_SYSTEM" || exit 68
unset "$1" || exit 67
shift
export GIT_CONFIG_SYSTEM
trap : INT
(exec -- "$@")'''


def validate_git_user(user: object, *, is_captured: bool = False) -> None:
    # Host Git can define just one field or explicitly set an empty value.
    if not isinstance(user, dict) or user.keys() - {"name", "email"} or (not is_captured and len(user) != 2):
        raise ValueError("git.user must contain only name and email")
    for key, value in user.items():
        if not isinstance(value, str) or re.search(r"[\x00\ud800-\udfff]", value):
            raise ValueError(f"git.user.{key} must be a UTF-8 string without NUL")
        if not is_captured and not value.strip():
            raise ValueError(f"git.user.{key} must be non-empty")


def build_git_config(user: dict[str, str]) -> str:
    # System scope keeps guest global and repository choices above these defaults.
    validate_git_user(user, is_captured=True)
    escapes = str.maketrans({'\\': r'\\', '"': r'\"', '\n': r'\n', '\t': r'\t', '\b': r'\b'})
    config = f'[include]\npath = "{SYSTEM_CONFIG}"\n[user]\n'
    for key, value in user.items():
        config += f'{key} = "{value.translate(escapes)}"\n'
    return config


def capture_git_user(git: dict, *, use_config: bool = True) -> dict[str, str]:
    if not use_config:
        return {}
    if "user" in git:
        validate_git_user(git["user"])
        return git["user"].copy()

    env = {key: os.environ[key] for key in ("HOME", "XDG_CONFIG_HOME", "PATH") if key in os.environ}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    user = {}
    try:
        for key in ("name", "email"):
            result = subprocess.run(
                ["git", "config", "--global", "--no-includes", "--null", "--get", f"user.{key}"],
                cwd="/", env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            )
            if result.returncode == 1:
                continue
            result.check_returncode()
            user[key] = result.stdout.removesuffix(b"\0").decode()
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        write_diagnostic("sbx: warning: cannot read global Git identity; skipping Git defaults", is_warning=True)
        return {}
    return user
