from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time
from tempfile import mkdtemp

from ..image.definitions import FILE_NAME
from ..image.generations import image_identity
from ..settings import is_image_path
from ..state import check_private_file, get_private_root
from .container import BindMount, Instance, require_unique_keys
from .process import check_status
from .disk import Disk, SEED_ID, _launch, _owner, _provision, is_generation, runtime_executable


_CREATE_TOOLS = '''
[ "$(readlink -e /opt)" = /opt ]
mkdir -m 700 /opt/sbx
[ "$(stat -c %u:%g:%a /opt/sbx)" = 0:0:700 ]
'''

_PRIVATE = '''
[ "$(readlink -e /opt/sbx)" = /opt/sbx ]
[ "$(stat -c %u:%g:%a /opt/sbx)" = 0:0:700 ]
'''

_UPLOAD = _PRIVATE + '''
umask 077
set -C
head -c "$2" > "$1"
[ "$(stat -c %u:%g:%a:%s "$1")" = "0:0:600:$2" ]
'''

_INSTALL = _UPLOAD + '''
[ "$(sha256sum "$1")" = "$3  $1" ]
chmod 755 "$1"
'''


class NotSubmitted(SystemExit):
    """The guest was not authorized to invoke this operation."""


class Uncertain(SystemExit):
    """Keep the journaled operation pending. Only its saved reply can settle it."""


PROCESS_TIMEOUT = 160


def _exchange(command: list, packet: bytes, permit: Callable[[], None]) -> bytes:
    deadline = time.monotonic() + PROCESS_TIMEOUT

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={"HOME": str(Path.home())}, bufsize=0) as child:
        def send(data: bytes) -> None:
            pending = memoryview(data)
            while pending:
                if not select.select([], [child.stdin], [], remaining())[1]:
                    raise TimeoutError
                written = os.write(child.stdin.fileno(), pending[:select.PIPE_BUF])
                if not written:
                    raise OSError
                pending = pending[written:]

        def read(limit: int) -> bytearray:
            result = bytearray()
            while len(result) < limit:
                if not select.select([child.stdout], [], [], remaining())[0]:
                    raise TimeoutError
                part = os.read(child.stdout.fileno(), min(65536, limit - len(result)))
                if not part:
                    break
                result.extend(part)
            return result

        try:
            send(packet + b"\n")
            if read(len(b"ready\n")) != b"ready\n":
                raise OSError
            permit()
            send(b"invoke\n")
            child.stdin.close()
            result = read((4 << 20) + 1)
            if len(result) > 4 << 20:
                raise ValueError
            if child.wait(timeout=remaining()):
                raise OSError
            return bytes(result)
        finally:
            if child.poll() is None:
                child.kill()


def _token(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _mounts(mounts: tuple[BindMount, ...]) -> list[dict]:
    return [{"destination": mount.destination, "kind": "file" if mount.kind == "file" else "directory",
             "writable": mount.is_writable} for mount in mounts]


def _has_digests(identity: dict) -> bool:
    layers = identity["layers"]
    return (isinstance(layers, list) and len(layers) > 0
            and all(isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)
                    for value in (identity["index"], identity["manifest"], *layers)))


def _check_anchor(generation: dict | None) -> None:
    if not (is_generation(generation) and isinstance(generation["stage"], str)
            and re.fullmatch(r"sbx/ubuntu:[0-9a-f]{32}", generation["stage"])
            and generation["identity"]["command"] == ["/bin/bash"] and _has_digests(generation["identity"])):
        raise SystemExit("sbx: expected a managed Ubuntu workspace anchor")


def _valid_identity(identity: dict) -> bool:
    if not isinstance(identity, dict) or identity.keys() != {"index", "manifest", "layers", "command"}:
        return False
    command = identity["command"]
    return (_has_digests(identity) and isinstance(command, list) and len(command) > 0
            and all(isinstance(arg, str) and re.fullmatch(r"[a-zA-Z0-9_./-]+", arg) for arg in command)
            and re.fullmatch(FILE_NAME, os.path.basename(command[0])) is not None
            and ("/" not in command[0] or is_image_path(command[0])))


def _valid_generation(generation: dict) -> bool:
    stage = r"sbx/(?:(?!sbx-)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?:|sbx-trust:[a-f0-9]{64}-)[0-9a-f]{32}"
    return (is_generation(generation) and isinstance(generation["stage"], str)
            and re.fullmatch(stage, generation["stage"]) and _valid_identity(generation["identity"]))


def _parent(identity: dict) -> str:
    # OCI ChainID commits to the unpacked layers in order, not the manifest digest.
    parent, *layers = identity["layers"]
    for layer in layers:
        parent = "sha256:" + hashlib.sha256(f"{parent} {layer}".encode()).hexdigest()
    return parent


def _valid_stamp(record: dict) -> bool:
    pid, start = record.get("pid"), record.get("start")
    return (type(pid) is int and 1 < pid < 1 << 32 and isinstance(start, str)
            and re.fullmatch(r"0|[1-9][0-9]{0,19}", start) is not None and int(start) < 1 << 64)


def _valid_inventory(reply: dict) -> bool:
    if (reply.keys() != {"state", "containers", "slots"} or reply["state"] != "ready"
            or not isinstance(reply["containers"], list) or not isinstance(reply["slots"], list)):
        return False
    available = {}
    for row in reply["slots"]:
        if (not isinstance(row, dict) or row.keys() != {"slot", "identity", "parent"}
                or not _token(row["slot"]) or row["slot"] in available
                or not _valid_identity(row["identity"]) or row["parent"] != _parent(row["identity"])):
            return False
        available[row["slot"]] = row["parent"]
    seen = set()
    pids = set()
    for row in reply["containers"]:
        if (not isinstance(row, dict) or row.keys() != {"container", "slot", "parent", "pid", "start", "processes"}
                or not _token(row["slot"]) or row["slot"] not in available or available.pop(row["slot"]) != row["parent"]
                or not _valid_stamp(row) or row["pid"] in pids or not isinstance(row["processes"], list)):
            return False
        pids.add(row["pid"])
        for token in (row["container"], *row["processes"]):
            if not _token(token) or token in seen:
                return False
            seen.add(token)
    return True


def _valid_reply(action: str, reply: dict, container: str | None, slot: str | None, identity: dict | None) -> bool:
    if not isinstance(reply, dict):
        return False
    if reply.get("state") == "error":
        # Only the fixed diagnostics from sbx-guest may reach the caller.
        return reply.keys() == {"state", "error"} and reply["error"] in (
            "invalid workspace request", "cannot verify workspace snapshot or exclusive runtime ownership",
            "local image does not match the pinned Linux arm64 generation",
            "workspace mount or target does not match the reviewed grants", "context deadline exceeded",
            f"workspace {action} failed; verify the running workspace before retrying",
        )
    if action == "prepare-image":
        return _valid_identity(identity) and reply == {
            "state": "prepared", "identity": identity, "parent": _parent(identity),
        }
    if action == "ensure":
        return (reply.keys() == {"state", "container", "slot", "parent", "pid", "start"}
                and reply["state"] == "running" and _valid_stamp(reply)
                and _token(container) and reply["container"] == container and _token(slot) and reply["slot"] == slot
                and _valid_identity(identity) and reply["parent"] == _parent(identity))
    if action == "inventory":
        return _valid_inventory(reply)
    if action in ("status", "clean"):
        if action == "clean" and reply.get("state") != "clean":
            return False
        if reply.get("state") in ("prepared", "running"):
            return reply.keys() == {"state"}
        return (reply.keys() == {"state", "exit"} and reply["state"] in ("exited", "clean")
                and type(reply["exit"]) is int and 0 <= reply["exit"] <= 255)
    if action == "release":
        return reply.keys() == {"state", "pid", "start"} and reply["state"] == "running" and _valid_stamp(reply)
    states = {"bootstrap": "ready", "prepare": "prepared", "retire": "retired", "shutdown": "stopped"}
    return action in states and reply == {"state": states[action]}


def provision(sandbox: str, generation: dict, *, source: dict | None = None) -> Disk:
    _check_anchor(generation)
    return _provision(sandbox, generation, source)


def require_detached(disk: Disk) -> None:
    if disk._request("workspace-detached") != {"state": "absent"}:
        raise SystemExit("sbx: cannot confirm release of the workspace disk")


@dataclass(frozen=True)
class Workspace:
    """One trusted anchor generation. Callers hold the workspace and disk locks."""

    container: Path
    disk: Disk
    instance: Instance

    def _native(self, action: str, **fields) -> dict:
        _check_anchor(self.instance.generation)
        return self.disk._request("workspace-" + action, **_owner(self.instance), **_launch(self.instance), **fields)

    def _run(self, *args, env: dict | None = None, timeout: int = 60, **kwargs) -> bytes:
        try:
            result = subprocess.run([self.container, *args], timeout=timeout, env={"HOME": str(Path.home()), **(env or {})},
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kwargs)
        except (OSError, subprocess.TimeoutExpired):
            raise SystemExit(f"sbx: cannot confirm container {args[0]}; check Apple Container") from None
        if args[0] in ("start", "stop", "delete"):
            check_status(result.returncode)
        if result.returncode:
            raise SystemExit(f"sbx: container {args[0]} failed; check Apple Container")
        return result.stdout

    def _require_running(self) -> None:
        if self.inspect() != "running":
            raise SystemExit("sbx: expected a running workspace VM")

    def _root(self, script: str, *args: str, **kwargs) -> bytes:
        self._require_running()
        return self._run("exec", "-i", "--user", "0:0", "--workdir", "/", self.instance.name,
                         "/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/bin/sh", "-ceu", script, "sh", *args, **kwargs)

    def install(self) -> None:
        try:
            with ExitStack() as handles:
                directory = runtime_executable().resolve(strict=True).parent
                folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
                handles.callback(os.close, folder)
                owners = (0, os.geteuid())
                info = os.fstat(folder)
                if info.st_uid not in owners or info.st_mode & 0o022:
                    raise OSError
                tools = []
                for name in ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc"):
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                    file = handles.enter_context(os.fdopen(fd, "rb"))
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_uid not in owners
                            or info.st_mode & 0o7022):
                        raise OSError
                    digest = hashlib.file_digest(file, "sha256").hexdigest()
                    file.seek(0)
                    tools.append((name, file, str(info.st_size), digest))
                self._root(_CREATE_TOOLS, input=b"")
                for name, file, size, digest in tools:
                    self._root(_INSTALL, f"/opt/sbx/{name}", size, digest, stdin=file)
        except OSError:
            raise SystemExit("sbx: check the guest tools installed beside sbx-runtime") from None

    def transition(self, action: str, *, agent_socket: str | None = None) -> None:
        transitions = {"start": ("stopped", "running"), "stop": ("running", "stopped"), "delete": ("stopped", None)}
        forward = action == "start" and self.instance.forward_agent
        if action not in transitions or forward != bool(agent_socket):
            raise SystemExit("sbx: invalid workspace transition or SSH agent selection")
        before, after = transitions[action]
        if self.inspect() != before:
            raise SystemExit(f"sbx: expected a {before} workspace VM before {action}")
        env = {"SSH_AUTH_SOCK": agent_socket} if forward else None
        self._run(action, self.instance.name, stdin=subprocess.DEVNULL, env=env)
        if self.inspect() != after:
            raise SystemExit(f"sbx: cannot confirm workspace VM {action}")

    def create(self) -> None:
        reply = self._native("create")
        if reply != {"state": "stopped"} or self.inspect() != "stopped":
            raise SystemExit("sbx: cannot confirm creation of a stopped workspace VM")

    def inspect(self) -> str | None:
        instance = self.inspect_details()
        return instance["status"]["state"] if instance else None

    def inspect_details(self) -> dict | None:
        reply = self._native("verify")
        try:
            instance = self.instance.inspect_details(self.container, data_disk=self.disk.path)
            state = instance["status"]["state"] if instance else None
        except (OSError, subprocess.TimeoutExpired, SystemExit) as error:
            if isinstance(error, SystemExit) and isinstance(error.code, int):
                raise
            raise SystemExit("sbx: cannot verify the workspace VM configuration") from None
        if reply != {"state": state or "absent"}:
            raise SystemExit("sbx: cannot confirm the workspace VM and disk attachment")
        self.disk.verify_file()
        return instance

    def _transfer_image(self, operation: str, stage: str, identity: dict) -> None:
        with ExitStack() as handles:
            directory = mkdtemp(dir=get_private_root() / "state")
            folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            handles.callback(os.close, folder)
            path = Path(directory) / "image.tar"

            def remove_export():
                with suppress(FileNotFoundError):
                    os.unlink(path.name, dir_fd=folder)
                if not os.path.samestat(os.fstat(folder), os.lstat(directory)):
                    raise OSError
                os.rmdir(directory)

            handles.callback(remove_export)
            self._run("image", "save", "--platform", "linux/arm64", "--output", path, stage, timeout=300,
                      env={"TMPDIR": directory}, umask=0o077, stdin=subprocess.DEVNULL)
            raw = self._run("image", "inspect", stage, stdin=subprocess.DEVNULL)
            try:
                row, = json.loads(raw, object_pairs_hook=require_unique_keys)
                name = stage.removeprefix("sbx/").split(":", 1)[0]
                if (row["configuration"]["name"] not in (stage, f"docker.io/{stage}")
                        or image_identity(row, stage, name) != identity):
                    raise ValueError
            except (KeyError, TypeError, ValueError, RecursionError):
                raise SystemExit("sbx: cannot verify the exported image generation") from None
            staging = os.fstat(folder)
            if staging.st_uid != os.geteuid() or stat.S_IMODE(staging.st_mode) != 0o700:
                raise OSError
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
            file = handles.enter_context(os.fdopen(fd, "rb"))
            info = os.fstat(fd)
            if not info.st_size:
                raise OSError
            # Apple Container's service can create a 0644 archive despite the CLI's umask.
            if (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o644
                    and info.st_uid == os.geteuid() and info.st_nlink == 1):
                os.fchmod(fd, 0o600)
            check_private_file(fd)
            # The guest verifies the pinned manifest, config and layer bytes before unpacking.
            self._root(_UPLOAD, f"/opt/sbx/{operation}.tar", str(info.st_size), stdin=file, timeout=300)

    def _process(self, operation: str, request: dict, before_invoke: Callable[[], None] | None) -> dict:
        permitted = False

        def permit() -> None:
            nonlocal permitted
            self.disk.verify_file()
            if before_invoke:
                before_invoke()
            # Once permission can reach the helper, only the saved reply can settle the intent.
            permitted = True

        action = request["action"]
        try:
            _check_anchor(self.instance.generation)
            self.disk.verify_file()
            fields = {"sandbox": self.disk.sandbox, "disk": self.disk.identity, **_owner(self.instance),
                      **_launch(self.instance), "operation": operation, "request": request}
            packet = json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode()
            raw = _exchange([runtime_executable(), "workspace-" + action], packet, permit)
            self.disk.verify_file()
            reply = json.loads(raw.decode(), object_pairs_hook=require_unique_keys)
        except (OSError, ValueError, RecursionError, SystemExit, subprocess.TimeoutExpired):
            if permitted:
                raise Uncertain(f"sbx: cannot confirm workspace {action}; check the saved reply") from None
            raise NotSubmitted(f"sbx: workspace {action} was not submitted") from None
        if not _valid_reply(action, reply, None, None, None):
            raise Uncertain("sbx: invalid workspace reply")
        return reply

    def _submit(
        self, operation: str, action: str, *, stage: str | None = None,
        before_invoke: Callable[[], None] | None = None, **fields,
    ) -> dict:
        if not _token(operation):
            raise NotSubmitted("sbx: invalid operation token")
        if "container" in fields and not _token(fields["container"]):
            raise NotSubmitted("sbx: invalid container token")
        if "process" in fields and (not _token(fields["process"]) or fields["process"] == fields["container"]):
            raise NotSubmitted("sbx: invalid process token")
        request = {"action": action, "generation": self.instance.name.removeprefix("sbx-r-"), **fields}
        try:
            payload = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode()
        except UnicodeError:
            raise NotSubmitted("sbx: expected UTF-8 workspace request text") from None
        if len(payload) > 1 << 20:
            raise NotSubmitted("sbx: workspace request exceeds 1 MiB")
        if action in ("prepare", "release"):
            return self._process(operation, request, before_invoke)
        try:
            if stage is not None:
                self._transfer_image(operation, stage, fields["identity"])
            self._root(_UPLOAD, f"/opt/sbx/{operation}.json", str(len(payload)), input=payload)
            self._require_running()
        except OSError:
            raise NotSubmitted("sbx: cannot stage the local image; check disk space and permissions") from None
        except SystemExit as error:
            raise NotSubmitted(error.code) from None
        try:
            reply = self._native("invoke", operation=operation)
        except SystemExit as error:
            raise Uncertain(error.code) from None
        if reply != {"state": "completed"}:
            raise Uncertain("sbx: cannot confirm workspace invocation")
        return self.observe(operation, action, container=fields.get("container"), slot=fields.get("slot"),
                            identity=fields.get("identity"))

    def observe(self, operation: str, action: str, *, container: str | None = None, slot: str | None = None,
                identity: dict | None = None) -> dict:
        """Read a journaled operation's saved result without reissuing the request."""
        if not _token(operation):
            raise SystemExit("sbx: invalid operation token")
        try:
            reply = self._native("observe", operation=operation)
        except SystemExit:
            raise Uncertain("sbx: cannot read the workspace reply") from None
        if _valid_reply(action, reply, container, slot, identity):
            return reply
        raise Uncertain("sbx: invalid workspace reply")

    def acknowledge(self, operation: str) -> None:
        """Remove the saved reply only after the caller has persisted the outcome."""
        if not _token(operation):
            raise SystemExit("sbx: invalid operation token")
        if self._native("ack", operation=operation) != {"state": "acknowledged"}:
            raise SystemExit("sbx: cannot confirm workspace acknowledgement")

    def bootstrap(self, operation: str) -> dict:
        return self._submit(operation, "bootstrap", mounts=_mounts(self.instance.mounts), ssh=self.instance.forward_agent)

    def _require_seed(self) -> None:
        if not SEED_ID.fullmatch(self.disk.sandbox) or self.instance.mounts or self.instance.forward_agent:
            raise NotSubmitted("sbx: expected a dedicated preparation disk without host grants")

    def bootstrap_seed(self, operation: str) -> dict:
        self._require_seed()
        return self._submit(operation, "bootstrap", seed=True, mounts=[], ssh=False)

    def prepare_image(self, operation: str, generation: dict) -> dict:
        self._require_seed()
        if not _valid_generation(generation):
            raise NotSubmitted("sbx: invalid preparation image generation")
        return self._submit(operation, "prepare-image", identity=generation["identity"], stage=generation["stage"])

    def inventory(self, operation: str) -> dict:
        if not _token(operation):
            raise NotSubmitted("sbx: invalid operation token")
        try:
            reply = self._native("inventory", operation=operation)
        except SystemExit as error:
            raise Uncertain(error.code) from None
        if not _valid_reply("inventory", reply, None, None, None):
            raise Uncertain("sbx: invalid workspace reply")
        return reply

    def ensure(self, operation: str, container: str, slot: str, generation: dict, *, mounts: tuple[BindMount, ...],
               ssh: bool, create: bool, previous: dict[str, str]) -> dict:
        if not (_token(slot) and _valid_generation(generation)):
            raise NotSubmitted("sbx: invalid workspace slot or image generation")
        if (create is not True or type(ssh) is not bool or (ssh and not self.instance.forward_agent)
                or not isinstance(mounts, tuple) or not all(m in self.instance.mounts for m in mounts)
                or len(set(mounts)) != len(mounts) or not isinstance(previous, dict) or previous):
            raise NotSubmitted("sbx: invalid workspace grants or slot history")
        return self._submit(operation, "ensure", container=container, slot=slot, identity=generation["identity"],
                            mounts=_mounts(mounts), ssh=ssh, create=create, previous=previous,
                            stage=generation["stage"])

    def prepare(self, operation: str, container: str, process: str, args: list[str], env: dict[str, str]) -> dict:
        if not (isinstance(args, list) and args and args[0]
                and all(isinstance(arg, str) and "\0" not in arg for arg in args)
                and isinstance(env, dict) and all(
                    isinstance(key, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                    and key not in ("HOME", "PATH", "SSH_AUTH_SOCK") and isinstance(value, str) and "\0" not in value
                    for key, value in env.items())):
            raise NotSubmitted("sbx: invalid workspace arguments or environment")
        return self._submit(operation, "prepare", container=container, process=process, args=args, env=env)

    def attach(self, process: str) -> subprocess.Popen:
        """Hand terminal I/O to the CLI. Only the guest receipt determines the exit status."""
        if not _token(process):
            raise SystemExit("sbx: invalid process token")
        self._require_running()
        return subprocess.Popen([
            self.container, "exec", "-it", "--user", "0:0", "--workdir", "/", self.instance.name,
            "/opt/sbx/sbx-guest", "attach", process,
        ], env={"HOME": str(Path.home())})

    def release(
        self, operation: str, container: str, process: str, *, before_invoke: Callable[[], None] | None = None,
    ) -> dict:
        return self._submit(operation, "release", container=container, process=process, before_invoke=before_invoke)

    def status(self, operation: str, container: str, process: str) -> dict:
        return self._submit(operation, "status", container=container, process=process)

    def clean(self, operation: str, container: str, process: str) -> dict:
        return self._submit(operation, "clean", container=container, process=process)

    def retire(self, operation: str, container: str) -> dict:
        return self._submit(operation, "retire", container=container)

    def shutdown(self, operation: str) -> dict:
        return self._submit(operation, "shutdown")
