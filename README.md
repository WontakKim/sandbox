# sbx

Open an interactive Bash shell in a fresh Ubuntu 24.04 ARM64 VM on an Apple Silicon Mac. Each invocation shares exactly one directory at `/workspace`, where the shell starts.

**The directory is writable, not a copy.** Changes and deletions affect your Mac immediately and survive exit. Choose a project directory without secrets. `sbx` doesn't automatically share your environment, credentials or SSH agent, but files inside the selected directory are accessible to the guest. `sbx` refuses to share `~/.sandbox`, anything inside it or any directory that contains it (including your home), even before first use. `~/.sandbox` must not be a symlink.

## Run

Use macOS 26 or later, [uv](https://docs.astral.sh/uv/) with Python 3.11+, and [Apple Container](https://github.com/apple/container/releases) on your `PATH` (tested with 1.8.0). The first launch may start Container services, install the recommended Linux kernel if missing, and download images. These downloads need internet access; Container keeps its cache and services after you exit.

Concurrent launches take turns checking and preparing Container, not running shells. Leave `~/.sandbox/state/startup.lock` in place, even between runs. You must own `~/.sandbox` and be the only user who can write to it. `sbx` creates `state` (`0700`) and its lock file (`0600`) if missing and refuses links or unsafe permissions instead of changing them.

From this checkout, run `uv run sbx .` or install `sbx` with `uv tool install .`. After local source changes, refresh the installed copy with `uv tool install --reinstall .`. To run `sbx` from any terminal, make sure the executable directory shown by `uv tool dir --bin` is on your `PATH`. Pass one relative or absolute directory:

```sh
sbx .
sbx ./src
sbx ~/Projects/example
```

Type `exit` or press Ctrl+D to remove the VM and return to your terminal. Files outside `/workspace` in the VM are disposable. Each session uses Apple Container's default CPU, memory and networking. Guest internet access depends on the host and Container network. If a session is forcibly killed, check `container list --all` for a leftover `sbx-` session before removing only its exact ID.

Run the CLI tests without launching VMs: `uv run python -m unittest discover -s tests -v`.

## Check local CA profiles

`sbx profiles` validates local profiles and prints one name per line, without starting Container, displaying certificates or adding trust. No profiles means no output. If any profile is invalid, fix the reported problem and rerun the command. To open a directory named `profiles`, use `sbx ./profiles` or `sbx -- profiles`.

Only use public CA certificates whose source you have verified. A successful check does not establish that a CA is trustworthy. Never put private keys, credentials or other files in a profile.

- Put one or more `.crt` files in `~/.sandbox/profiles/company/certs/`, one PEM CA certificate per file. Replace `company` with up to 63 lowercase ASCII letters, digits or internal hyphens. Command names, `ubuntu`, `claude`, `codex` and names starting with `sbx-` are reserved.
- Start filenames with a letter or digit and use only ASCII letters, digits, dots, underscores and hyphens. Names must differ by more than case. Use regular files, not links. You must own the files and directories from `~/.sandbox` down; group and others must not have write permission.
