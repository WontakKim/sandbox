"""Opt-in network, consent and mount checks with the checkout's sbx and Apple Container."""

from contextlib import ExitStack, contextmanager
import errno
from hashlib import sha256
import http.server
import json
import os
from pathlib import Path
import pty
import re
import secrets
import select
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tomllib
import unittest
from unittest.mock import patch

import sbx
from sbx.image.definitions import load_builtin
from sbx.image.generations import current_image
from sbx.runtime import ownership
from sbx.runtime.container import BindMount
from sbx.workspace import persistent
from sbx.workspace.shares import capture_shares
from sbx.settings import open_private_directory
from sbx.state import get_private_root, read_state, state_lock, write_state


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-I", "-B", Path(sys.executable).with_name("sbx")]
INIT = "ghcr.io/apple/containerization/vminit:0.60.1"
DEFAULTS = "trust_host_cas: false\nnetwork:\n  default: deny\n"
LOOPBACK = "127.0.0.1"
CHECK_READ_ONLY = """perl -e 'open(my $file, ">>", shift) and die "writable"; die "not EROFS: $!" unless $!{EROFS}'"""


def run(*command, cwd=None, check=True, timeout=30):
    return subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=timeout, check=check)


def read_ubuntu_record():
    # state_lock creates directories and lock files. Only open existing state in the caller's home.
    with (open_private_directory(get_private_root(), check_entries=False) as root,
          open_private_directory("state", root, check_entries=False) as state):
        if stat.S_IMODE(os.fstat(state).st_mode) != 0o700:
            raise PermissionError("expected private state with mode 0700")
        record = read_state(state, "images", "image-ubuntu")
    # A stale definition would trigger an automatic rebuild during the live checks.
    if (not record or set(record) != {"current", "inputs"} or not isinstance(record["current"], dict)
            or record["inputs"] != load_builtin("ubuntu").build_identity("ubuntu", None)):
        raise RuntimeError("need a completed, managed sbx/ubuntu:latest build matching this checkout")
    return record


class Terminal:
    def __init__(self, test, *args):
        self.test = test
        self.output = b""
        self.master, slave = pty.openpty()
        test.addCleanup(os.close, self.master)
        try:
            termios.tcsetwinsize(slave, (40, 160))
            self.process = subprocess.Popen([*CLI, *map(str, args)], cwd=test.workspace, start_new_session=True,
                                            stdin=slave, stdout=slave, stderr=slave)
            test.addCleanup(self.close)
        finally:
            os.close(slave)

    def read(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([self.master], [], [], remaining)[0]:
            raise TimeoutError(f"no terminal response: {self.output[-400:]!r}")
        try:
            data = os.read(self.master, 65536)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            return False
        self.output += data
        return bool(data)

    def expect(self, pattern, timeout=30):
        deadline = time.monotonic() + timeout
        while not (match := re.search(pattern, self.output)):
            if not self.read(deadline):
                self.test.fail(f"terminal closed before {pattern!r}: {self.output[-400:]!r}")
        result = self.output[:match.end()]
        self.output = self.output[match.end():]
        return result.decode(errors="replace")

    def send(self, line):
        data = (line + "\n").encode()
        self.test.assertEqual(os.write(self.master, data), len(data))

    def finish(self, expected=None, *, timeout=45):
        deadline = time.monotonic() + timeout
        while self.read(deadline):
            pass
        code = self.process.wait(timeout=5)
        if expected is not None:
            self.test.assertEqual(code, expected, self.output[-400:])
        return code

    def close(self):
        if self.process.poll() is None:
            try:
                # A blank answer cancels either confirmation; a live shell then exits normally.
                self.send("\nexit 0")
                self.finish()
            finally:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=5)
                        raise

    def reject(self, answer="", reason="cancelled"):
        self.send(answer)
        self.test.assertGreater(self.finish(), 0)
        self.test.assertIn(reason.encode(), self.output)

    def shell(self):
        self.expect(rb"\$ ", timeout=60)
        self.command('test "$(id -u)" -ne 0 && test "$PWD" = /workspace')
        return self

    def command(self, command):
        # Neither terminal echo nor shell history contains the formatted status marker.
        token = secrets.token_hex(12)
        self.send(command + f"; printf '\\n<%s>:%s\\n' {token} \"$?\"")
        output = self.expect(f"<{token}>:".encode() + rb"\d+\r*\n", timeout=15)
        self.test.assertTrue(output.rstrip().endswith(f"<{token}>:0"), output[-400:])

    def exit(self):
        self.send("exit 0")
        self.finish(0)


class Endpoint(http.server.ThreadingHTTPServer):
    def __init__(self):
        super().__init__((LOOPBACK, 0), RequestHandler)
        self.path, self.token = secrets.token_hex(12), secrets.token_hex(16)
        self.accepts = 0

    def get_request(self):
        # Even a connection that never sends an HTTP request would violate a denial.
        request = super().get_request()
        self.accepts += 1
        return request


class RequestHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/" + self.server.path:
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.server.token.encode())

    def log_message(self, *args):
        pass


# Send a unique greeting, then wait for EOF before returning the binary reply.
SERVICE = r'''
alarm 300;
my ($port, $token) = @ARGV;
my $server = IO::Socket::INET->new(LocalAddr=>"127.0.0.1", LocalPort=>$port, Listen=>4, ReuseAddr=>1) or die;
while (my $client = $server->accept) {
    $client->autoflush(1);
    print $client $token;
    my $data = do { local $/; <$client> };
    print $client scalar reverse($data);
}
'''
READY = r'''
alarm 6;
my ($port, $token) = @ARGV;
my $client;
until ($client = IO::Socket::INET->new(PeerAddr=>"127.0.0.1", PeerPort=>$port)) { select undef,undef,undef,0.05 }
read($client, my $reply, length($token));
die unless $reply eq $token;
'''


def free_port():
    with socket.socket() as probe:
        probe.bind((LOOPBACK, 0))
        return probe.getsockname()[1]


class WorkspaceTestCase(unittest.TestCase):
    def setUp(self):
        self.assertEqual(os.getuid(), os.geteuid())
        self.assertNotEqual(os.getuid(), 0, "run as a regular user")
        self.assertTrue(Path(sbx.__file__).samefile(ROOT / "src/sbx/__init__.py"), "run through uv in this checkout")
        self.assertTrue(CLI[-1].is_file() and sys.prefix != sys.base_prefix, "missing uv environment's sbx script")
        container = shutil.which("container")
        helper = shutil.which("sbx-network")
        self.assertIsNotNone(container, "install Apple Container 1.8.0")
        self.assertIsNotNone(helper, "build both network helpers from this checkout")
        runtime = shutil.which("sbx-runtime")
        self.assertIsNotNone(runtime, "build sbx-runtime from this checkout")
        record = read_ubuntu_record()
        root = Path(tempfile.mkdtemp(prefix="sbx-network-")).resolve()
        self.keep = False
        self.addCleanup(self.remove_directory, root)
        self.home, self.workspace, tools = root / "home", root / "workspace", root / "bin"
        for directory in (self.home, self.workspace, tools):
            directory.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, clear=True, HOME=str(self.home), CFFIXED_USER_HOME=str(self.home),
                                     PATH=f"{tools}:/usr/bin:/bin", TMPDIR=str(root), NO_COLOR="1"))
        self.container = Path(container).resolve(strict=True)
        self.assertTrue(run(self.container, "--version").stdout.startswith("container CLI version 1.8.0 "))
        status = json.loads(run(self.container, "system", "status", "--format", "json").stdout)
        self.assertEqual(status["status"], "running", "start Apple Container before testing")
        self.assertTrue((Path(status["paths"]["appRoot"]) / "kernels/default.kernel-arm64").is_file())
        properties = tomllib.loads(run(self.container, "system", "property", "list").stdout)
        self.assertEqual(properties["vminit"]["image"], INIT)
        run(self.container, "image", "inspect", INIT)
        with state_lock("images") as state:
            write_state(state, "images", "image-ubuntu", record)
            self.generation = current_image(self.container, state, "ubuntu")
            self.assertIsNotNone(self.generation)
        self.before = {row["id"] for row in self.inventory()}
        (tools / "sbx-runtime").symlink_to(Path(runtime).resolve(strict=True))
        self.prepare_tools(tools, Path(helper).resolve(strict=True))
        self.config = self.home / ".sbx/config.yaml"
        self.config.touch(mode=0o600)
        self.config.write_text(DEFAULTS)
        self.state = self.home / ".sbx/state"
        self.disk = None
        self.expected_shares = {}
        self.addCleanup(self.remove_disk)

    def prepare_tools(self, tools, helper):
        runtime = (tools / "sbx-runtime").resolve(strict=True)
        directory = runtime.parent.stat()
        self.assertEqual(directory.st_uid, os.geteuid())
        self.assertEqual(stat.S_IMODE(directory.st_mode), 0o700, "use a private directory for the runtime helpers")
        guests = ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc")
        for name in guests:
            info = runtime.with_name(name).lstat()
            self.assertTrue(stat.S_ISREG(info.st_mode) and info.st_size and not info.st_mode & 0o7022, name)
            self.assertEqual(info.st_uid, os.geteuid(), name)
        # Workspace.install reads these files next to the resolved runtime, here the private guard.
        for name in guests:
            shutil.copyfile(runtime.with_name(name), tools / name)
            (tools / name).chmod(0o600)
        guest = helper.with_name("sbx-network-guest")
        self.assertTrue(guest.is_file() and os.access(guest, os.X_OK), "build sbx-network-guest beside sbx-network")
        (tools / "sbx-network").symlink_to(helper)
        # A disappearing prerequisite must not turn a launch or cleanup into system setup.
        identity = self.workspace.lstat()
        settings = {"container": str(self.container), "runtime": str(runtime), "generation": self.generation,
                    "workspace": [identity.st_dev, identity.st_ino],
                    "before": [sha256(name.encode()).hexdigest() for name in self.before]}
        (tools / "guard.json").write_text(json.dumps(settings))
        for name in ("container", "sbx-runtime"):
            guard = tools / "guard"
            command = shlex.join([sys.executable, "-I", "-B", str(ROOT / "tests/integration_guard.py"), str(tools / name)])
            guard.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
            guard.chmod(0o700)
            guard.replace(tools / name)

    @contextmanager
    def prevent_vm_changes(self):
        # A broken exclusion check must never attempt a second attachment, even briefly.
        with tempfile.TemporaryDirectory() as tools:
            blocked = Path(tools) / "mutation"
            for name, allowed in (("container", "system:status|list:*|inspect:*|image:inspect|image:list"),
                                  ("sbx-runtime", "workspace-verify:|workspace-detached:")):
                executable = shutil.which(name)
                self.assertIsNotNone(executable)
                guard = Path(tools) / name
                guard.write_text(f'''#!/bin/sh
case "$1:$2" in
    {allowed}) exec {shlex.quote(executable)} "$@" ;;
    *) : > {shlex.quote(str(blocked))}; exit 1 ;;
esac
''')
                guard.chmod(0o700)
            with patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"):
                yield
            self.assertFalse(blocked.exists(), "unexpected VM mutation requested")

    def inventory(self):
        return json.loads(run(self.container, "list", "--all", "--format", "json").stdout)

    def workspace_ids(self):
        return [row["id"] for row in self.inventory() if any(
            mount.get("source") == str(self.workspace) for mount in row["configuration"]["mounts"])]

    @contextmanager
    def project_lock(self, key):
        # Wait for a Reaper poll, but bound the wait in case a CLI holds the lock across a prompt.
        deadline = time.monotonic() + 30
        with ExitStack() as stack:
            while True:
                try:
                    state = stack.enter_context(state_lock(key, wait=False))
                    break
                except SystemExit as error:
                    if not isinstance(error.__context__, BlockingIOError) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            yield state

    def target(self, *, for_cleanup=False):
        key, project = persistent.project_identity(self.workspace)
        with self.project_lock(key) as state:
            record = persistent.read_project(state, key)
            if record is None:
                return None
            instance = record["instance"]
            name = instance["id"]
            self.assertRegex(name, r"^sbx-p-[0-9a-f]{32}$")
            self.assertFalse(name in self.before, "refusing a pre-existing ID")
            self.assertEqual(instance["project"], project)
            self.assertEqual(instance["generation"], self.generation)
            if record["slots"]:
                self.environment, = record["slots"]
            else:
                self.assertTrue(for_cleanup and not record["tasks"] and not record["processes"])
            self.active_mode = "off" if record.get("use_config") else "bare"
            for slot in record["slots"].values():
                self.assertEqual(slot["image"], "ubuntu")
                self.assertEqual(slot["generation"], self.generation)
                self.assertIsNone(slot["trust"])
            self.assertIsNone(record["intent"])
            identity = self.workspace.lstat()
            self.assertEqual((instance["device"], instance["inode"]), (identity.st_dev, identity.st_ino))
            run_id = record["run_id"]
            if for_cleanup:
                pins = self.home.parent / "bin"
                self.assertTrue(json.loads((pins / name).read_text()) == [instance, record["disk"]],
                                "refusing to clean up an unverified disk")
                if run_id:
                    self.assertTrue((pins / run_id).read_text() == persistent.make_instance(record).token,
                                    "refusing to clean up an unverified VM")
            if run_id is not None:
                self.assertRegex(run_id, r"^sbx-r-[0-9a-f]{32}$")
                self.assertNotIn(run_id, self.before, "refusing a pre-existing run")
                self.assertEqual(record["shares"], self.expected_shares)
                self.assertEqual(self.workspace_ids(), [run_id])
            else:
                self.assertFalse(self.workspace_ids())
            with persistent.lock_disk(state, record) as fd:
                info = os.fstat(fd)
                status = persistent.inspect(self.container, record)
                self.assertEqual(status, "running" if run_id else "stopped")
            if self.disk is not None and name != self.disk:
                self.assertFalse((self.home / ".sbx/runtime" / self.disk).exists())
                self.assertTrue(persistent.read_state(state, "workspaces", self.disk)["removed"])
            if name != self.disk:
                self.disk = name
                self.identity = info
            self.assertTrue(os.path.samestat(self.identity, info))
            self.assertEqual(name, self.disk)
            return status, len(record["processes"]), run_id

    def verify(self, count):
        if not count:
            self.assertIsNone(self.target())
            self.assertFalse(self.workspace_ids())
            self.assertFalse(list(self.state.glob("operations/*.lease")))
            self.assertFalse(list(self.home.glob(".sbx/runtime/sbx-p-*")))
            self.assertFalse(list(self.state.glob("operations/*.sock")))
            self.assertEqual(self.inventory_json("ls"), [])
            self.assertEqual(self.inventory_json("ps"), [])
            return None
        actual, processes, run_id = self.target()
        self.assertEqual((actual, processes), ("running", count))
        self.verify_rows("running", count)
        return run_id

    def inventory_json(self, *query):
        # A Reaper poll can briefly exclude inventory. Never mask a second diagnostic.
        key, _ = persistent.project_identity(self.workspace)
        locks = ["startup", key]
        if self.disk is not None:
            locks.append(f"disk-{self.identity.st_dev}-{self.identity.st_ino}")
        busy = BlockingIOError(errno.EWOULDBLOCK, os.strerror(errno.EWOULDBLOCK))
        contention = {f"sbx: cannot lock ~/.sbx/state/locks/{lock}.lock: {busy}\n" for lock in locks}
        remaining = 30
        deadline = time.monotonic() + remaining
        while True:
            try:
                result = run(*CLI, *query, "--format", "json", cwd=self.workspace, timeout=remaining)
            except subprocess.CalledProcessError as error:
                if error.returncode != 1 or error.stderr not in contention or deadline - time.monotonic() <= 0.05:
                    raise
                time.sleep(0.05)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
            else:
                return json.loads(result.stdout)

    def verify_rows(self, status, count):
        summary, = self.inventory_json("ls")
        self.assertEqual(summary["id"], self.disk)
        self.assertEqual(summary["workspace"], str(self.workspace))
        self.assertEqual(summary["access"], "rw")
        self.assertEqual((summary["state"], summary["processes"]), (status, count))
        details = self.inventory_json("ls", self.disk)
        self.assertEqual(summary["environment_count"], 1)
        for field in ("id", "workspace", "access", "state", "processes", "environment_count"):
            self.assertEqual(details[field], summary[field])
        self.assertEqual(details["environments"], [{
            "id": self.environment, "image": "ubuntu", "trust": self.active_mode,
            "source": "builtin", "mode": "shared", "processes": count, "notes": [],
        }])

    def remove_directory(self, root):
        if self.keep:
            self.fail(f"cleanup not confirmed; retained test home and workspace in {root}")
        shutil.rmtree(root)

    def verify_seeds(self):
        self.assertFalse(list(self.home.glob(".sbx/cache/staging/*")), "unconfirmed seed disk")
        saved = self.home.parent / "bin/seed-vm"
        if saved.exists():
            seed = json.loads(saved.read_text())["request"]
            self.assertFalse(os.path.lexists(seed["workspace"]), "unconfirmed seed placeholder")
            for row in self.inventory():
                self.assertNotEqual(seed["run"]["id"], row["id"], "unconfirmed seed VM")
                for mount in row["configuration"]["mounts"]:
                    source = Path(mount["source"])
                    self.assertFalse(source.is_relative_to(self.home / ".sbx/cache"), "cache is still mounted")
                    self.assertNotEqual(source, Path(seed["workspace"]), "seed placeholder is still mounted")

    def remove_disk(self):
        self.keep = True
        self.verify_seeds()
        target = self.target(for_cleanup=True)
        if target:
            self.assertEqual(target[1], 0)
            self.assertEqual(self.target(for_cleanup=True), target)
            run(*CLI, "stop", self.disk, cwd=self.workspace)
            self.assertIsNone(self.target(for_cleanup=True))
        self.assertFalse(self.workspace_ids())
        self.assertFalse(list(self.home.glob(".sbx/runtime/sbx-p-*")))
        self.assertFalse(list(self.state.glob("workspaces/project-*.json")))
        self.assertFalse(list(self.state.glob("operations/*.lease")))
        self.keep = False


class NetworkIntegrationTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.first, self.second = self.endpoint(), self.endpoint()
        self.token = secrets.token_hex(16)

    def endpoint(self):
        server = self.enterContext(Endpoint())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server

    def reverse(self, shell, server, allowed, host="host.sbx"):
        accepts = server.accepts
        url = f"http://{host}:{server.server_port}/{server.path}"
        fetch = f"curl -q -4 -fsS --noproxy '*' --max-time 3 {url}"
        if allowed:
            shell.command(f'body=$({fetch}) && test "$body" = {server.token}')
            self.assertGreater(server.accepts, accepts, url)
        else:
            shell.command(f"connections=$({fetch} -o /dev/null -w '%{{num_connects}}' 2>/dev/null); "
                          'status=$?; test "$connections" = 0 && [[ $status = 7 || $status = 28 ]]')
            self.assertEqual(server.accepts, accepts, url)

    def listen(self, shell, port):
        args = f"{port} {self.token}-{port}"
        service = f"perl -MIO::Socket::INET -e {shlex.quote(SERVICE)} {args}"
        shell.command(f"{service} </dev/null >/dev/null 2>&1 & service=$!; "
                      f"perl -MIO::Socket::INET -e {shlex.quote(READY)} {args}")

    def listeners(self, port):
        info = run("/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn", check=False)
        self.assertIn(info.returncode, (0, 1))
        self.assertFalse(info.stderr)
        return {line[1:] for line in info.stdout.splitlines() if line.startswith("n")}

    def forwarded(self, port):
        deadline = time.monotonic() + 10
        while not (listeners := self.listeners(port)):
            if time.monotonic() >= deadline:
                self.fail(f"no Mac listener on port {port}")
            time.sleep(0.05)
        self.assertEqual(listeners, {f"{LOOPBACK}:{port}"})
        with socket.create_connection((LOOPBACK, port), timeout=6) as client, client.makefile("rb") as reply:
            greeting = f"{self.token}-{port}".encode()
            self.assertEqual(reply.read(len(greeting)), greeting)
            data = secrets.token_bytes(65536)
            client.sendall(data)
            client.shutdown(socket.SHUT_WR)
            self.assertTrue(reply.read(len(data) + 1) == data[::-1], "binary reply after EOF did not match")

    def closed(self, port, *, guest_listening=False):
        # A new guest listener may not have reached the asynchronous monitor yet.
        deadline = time.monotonic() + (2 if guest_listening else 0)
        while True:
            self.assertFalse(self.listeners(port))
            with socket.socket() as probe:
                probe.settimeout(3)
                self.assertEqual(probe.connect_ex((LOOPBACK, port)), errno.ECONNREFUSED)
            if time.monotonic() >= deadline:
                return
            time.sleep(0.1)

    def changed(self, count, *args, changes=()):
        terminal = Terminal(self, *args)
        prompt = terminal.expect(rb"Choice \[3\]:")
        self.assertIn(self.disk, prompt)
        self.assertIn(f"Active Processes: {count}", prompt)
        for text in ("1. Restart Workspace", "2. Continue with current settings", "3. Cancel", *changes):
            self.assertIn(text, prompt)
        return terminal

    def warning(self, terminal, count, question):
        prompt = terminal.expect(re.escape(question.encode()))
        for text in (f"Active Processes: {count}", "end all Processes", "background processes",
                     "unsaved work", "discard", "mounted host"):
            self.assertIn(text, prompt)
        return prompt

    def force_stop(self, count):
        terminal = Terminal(self, "stop", self.disk, "--force")
        self.warning(terminal, count, "Stop the entire Workspace? [y/N]")
        return terminal

    def approval(self, terminal, forward, reverse, *, restart=False):
        if restart:
            terminal.send("1")
            question = "Restart Workspace and grant this access until the Workspace stops? [y/N]"
            prompt = self.warning(terminal, 1, question)
        else:
            prompt = terminal.expect(rb"Allow this access until the Workspace stops\? \[y/N\]")
        self.assertIn(".sbx/config.yaml", prompt)
        if forward:
            self.assertIn(f"Forward TCP {forward}:", prompt)
        else:
            self.assertNotIn("Forward TCP", prompt)
        self.assertIn("any guest process can reach Mac 127.0.0.1", prompt)
        ports = re.search(r"Reverse TCP ([\d, ]+):", prompt)
        self.assertIsNotNone(ports)
        self.assertCountEqual(map(int, ports[1].split(",")), reverse)
        return terminal

    def open_argument_probe(self, *flags):
        script = '''[[ -t 0 && -t 1 && $PWD == /workspace && $(stty size) == '40 160' ]] || exit 1
printf '<%s>' "$#" "$@"
read -r && exit 37'''
        terminal = Terminal(self, *flags, "-w", self.workspace, "--", "-c", script, "probe",
                            "--help", "two words", "", "--", "$HOME; $(false)", "한 글")
        expected = "<6><--help><two words><><--><$HOME; $(false)><한 글>"
        terminal.expect(re.escape(expected.encode()), timeout=60)
        return terminal

    def test_missing_workspace_settings_are_protected_even_without_config(self):
        settings = self.workspace / ".sbx"
        self.assertFalse(settings.exists())
        shell = Terminal(self, "--no-config").shell()
        shell.command("test -d .sbx")
        shell.command(f"{CHECK_READ_ONLY} .sbx/config.yaml")
        shell.command("mkdir -p nested/.sbx && touch nested/.sbx/source")
        shell.exit()
        self.verify(0)
        self.assertEqual(list(settings.iterdir()), [])
        self.assertTrue((self.workspace / "nested/.sbx/source").is_file())

    def test_guest_arguments_without_config(self):
        terminal = self.open_argument_probe("--no-config")
        terminal.send("")
        terminal.finish(37)
        self.verify(0)

    def test_project_process_settings(self):
        self.config.write_text(DEFAULTS + "env: [MODE=global, KEEP=host]\n"
                               "git: {user: {name: Global, email: global@example.invalid}}\n")
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("env: [MODE=first]\ngit: {}\n")
        run("git", "init", "--template=", "-q", cwd=self.workspace)
        run("git", "add", "--", ".sbx/config.yaml", cwd=self.workspace)
        first = Terminal(self).shell()
        original = self.verify(1)
        first.command('[[ $MODE == first && $KEEP == host && $(git config user.name) == Global ]]')
        guest_git = "git -c safe.directory=/workspace"
        first.command(f"{guest_git} diff --quiet -- .sbx/config.yaml")
        project.write_text("env: [MODE=second]\ngit: {user: {name: Project, email: project@example.invalid}}\n")
        run("git", "add", "--", ".sbx/config.yaml", cwd=self.workspace)
        staged_blob = run("git", "rev-parse", ":.sbx/config.yaml", cwd=self.workspace).stdout.strip()
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        peer.command('[[ $MODE == second && $KEEP == host && $(git config user.name) == Project ]]')
        peer.command('test "$(git config user.email)" = project@example.invalid')
        peer.command(f'test "$({guest_git} rev-parse :.sbx/config.yaml)" = {staged_blob}')
        peer.command(f'test "$({guest_git} hash-object .sbx/config.yaml)" = {staged_blob}')
        peer.command(f"{guest_git} diff --quiet -- .sbx/config.yaml")
        first.command('[[ $MODE == first && $(git config user.name) == Global ]]')
        peer.exit()
        first.exit()
        self.verify(0)
        status = run("git", "status", "--porcelain", "--", ".sbx/config.yaml", cwd=self.workspace)
        self.assertEqual(status.stdout, "A  .sbx/config.yaml\n")

    def test_join_with_different_guest_arguments(self):
        first = Terminal(self, "-w", self.workspace, "ubuntu", "--", "-s", "--", "first").shell()
        original = self.verify(1)
        peer = self.open_argument_probe("ubuntu")
        self.assertEqual(self.verify(2), original)
        peer.send("")
        peer.finish(37)
        self.assertEqual(self.verify(1), original)
        first.command('[[ $# == 1 && $1 == first ]]')
        first.exit()
        self.verify(0)

    def test_image_shell_shares_workspace_and_localhost_but_isolates_guest_writes(self):
        first = Terminal(self).shell()
        original = self.verify(1)
        first.command(f"printf %s {self.token} > ~/saved && cp ~/saved source && cp ~/saved /tmp/saved")
        port = free_port()
        self.listen(first, port)
        peer = Terminal(self, "shell", "ubuntu").shell()
        self.assertEqual(self.verify(2), original)
        peer.command(f'[[ $(< ~/saved) == {self.token} && $(< /tmp/saved) == {self.token} ]]')
        isolated = Terminal(self, "shell", "ubuntu", "-i").shell()
        isolated.command(f'[[ $(< source) == {self.token} && ! -e ~/saved && ! -e /tmp/saved ]]')
        isolated.command(f"perl -MIO::Socket::INET -e {shlex.quote(READY)} {port} {self.token}-{port}")
        isolated.command("touch ~/private /tmp/private && printf %s updated > source")
        peer.command('[[ $(< source) == updated && ! -e ~/private && ! -e /tmp/private ]]')
        details = self.inventory_json("ls", self.disk)
        self.assertCountEqual([(item["mode"], item["processes"]) for item in details["environments"]],
                              [("shared", 2), ("isolated", 1)])
        isolated.exit()
        self.assertEqual(self.verify(2), original)
        peer.exit()
        first.exit()
        self.verify(0)

    def test_config_mode_restart_and_final_exit_discard_writable_homes(self):
        first = Terminal(self).shell()
        runs = {self.verify(1)}
        self.assertEqual(self.active_mode, "off")
        first.command(f"printf %s {self.token}-off > ~/saved")

        bare = Terminal(self, "--no-config")
        prompt = bare.expect(rb"Choice \[3\]:")
        for detail in (self.disk, "Active Processes: 1", "Switch from configured access to --no-config", "3. Cancel"):
            self.assertIn(detail, prompt)
        self.assertNotIn("Continue with current settings", prompt)
        bare.send("1")
        self.warning(bare, 1, "Restart Workspace and apply changes? [y/N]")
        self.assertIn(self.verify(1), runs)
        bare.send("y")
        bare.shell()
        first.finish()
        run_id = self.verify(1)
        self.assertNotIn(run_id, runs)
        runs.add(run_id)
        self.assertEqual(self.active_mode, "bare")
        bare.command(f"test ! -e ~/saved && printf %s {self.token}-bare > ~/saved")
        bare.exit()
        self.verify(0)

        for mode, flags in (("off", ()), ("bare", ("--no-config",))):
            shell = Terminal(self, *flags).shell()
            run_id = self.verify(1)
            self.assertNotIn(run_id, runs)
            runs.add(run_id)
            self.assertEqual(self.active_mode, mode)
            shell.command("test ! -e ~/saved")
            shell.exit()
            self.verify(0)

    def test_additional_shares_and_file_replacement_across_fresh_workspaces(self):
        script = self.home / ".claude/statusline.sh"
        script.parent.mkdir()
        script.write_text(self.token)
        output = self.home / "output"
        output.mkdir()
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("share:\n  - ~/.claude/statusline.sh\n"
                           "  - {source: ~/output, target: /mnt/output, writable: true}\n")
        settings = {"share": ["~/.claude/statusline.sh", {
            "source": "~/output", "target": "/mnt/output", "writable": True,
        }]}
        shares = capture_shares(settings, ["bash"], self.workspace, use_config=True)
        self.assertEqual(shares.mounts, (
            BindMount(str(script), "/home/sandbox/.claude/statusline.sh", "file", writable=False),
            BindMount(str(output), "/mnt/output", "directory", writable=True),
        ))
        self.expected_shares = persistent.share_record(shares)

        first = Terminal(self)
        prompt = first.expect(rb"\[y/N\]")
        for detail in ("read-only", str(script), "read-write", str(output), "/mnt/output"):
            self.assertIn(detail, prompt)
        first.send("y")
        first.shell()
        original = self.verify(1)
        first.command("cp ~/.claude/statusline.sh ~/saved")
        first.command(f"{CHECK_READ_ONLY} ~/.claude/statusline.sh")
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        peer.command("cp ~/.claude/statusline.sh /mnt/output/result")
        self.assertEqual((output / "result").read_text(), self.token)
        peer.exit()
        first.exit()
        self.assertIsNone(self.verify(0))

        updated = self.home / "updated"
        updated.write_text("replacement")
        updated.replace(script)
        current = capture_shares(settings, ["bash"], self.workspace, use_config=True)
        self.assertEqual(current.mounts, shares.mounts)
        self.expected_shares = persistent.share_record(current)
        resumed = Terminal(self)
        prompt = resumed.expect(rb"\[y/N\]")
        for detail in ("replac", str(script), str(self.workspace)):
            self.assertIn(detail, prompt)
        self.assertIsNone(self.verify(0))
        resumed.send("y")
        resumed.shell()
        self.assertNotEqual(self.verify(1), original)
        resumed.command('test ! -e ~/saved && test "$(< ~/.claude/statusline.sh)" = replacement')
        resumed.command(f"{CHECK_READ_ONLY} ~/.claude/statusline.sh")
        resumed.exit()
        self.verify(0)

    def test_new_environment_discards_guest_package_and_applies_mount_changes(self):
        first = Terminal(self).shell()
        runs = {self.verify(1)}
        first.command(f"cd ~ && printf %s {self.token} > saved && "
                      "mkdir -p package/DEBIAN package/usr/bin installed/var/lib/dpkg")
        first.command(r"printf '%s\n' 'Package: sbx-probe' 'Version: 1' 'Architecture: all' "
                      "'Maintainer: Tester <test@example.invalid>' 'Description: Disk probe' > package/DEBIAN/control")
        first.command(r"printf '%s\n' '#!/bin/sh' 'printf installed' > package/usr/bin/sbx-probe && "
                      "chmod +x package/usr/bin/sbx-probe")
        first.command('dpkg-deb --build package probe.deb && '
                      'dpkg --force-not-root --root="$HOME/installed" -i probe.deb')
        first.command('test "$(~/installed/usr/bin/sbx-probe)" = installed')
        first.command('status=$(dpkg-query --admindir="$HOME/installed/var/lib/dpkg" '
                      "-W -f='${Status}' sbx-probe) && test \"$status\" = 'install ok installed'")
        first.exit()
        self.verify(0)

        inputs, data = self.home / "inputs", self.home / "data"
        inputs.mkdir()
        data.mkdir()
        (inputs / "one").write_text("original")
        (inputs / "two").write_text("replacement")
        (data / "item").write_text("content")
        for source, mode in (("one", "ro"), ("one", "rw"), ("one", "ro"),
                             (None, None), ("one", "ro"), ("two", "ro")):
            entries = [
                {"source": f"~/inputs/{source}", "target": "/mnt/note", "writable": mode == "rw"},
                {"source": "~/data", "target": "/mnt/data", "writable": mode == "rw"},
            ] if source else []
            self.config.write_text(DEFAULTS + f"share: {json.dumps(entries)}\n")
            shares = capture_shares({"share": entries}, ["bash"], self.workspace, use_config=True)
            self.expected_shares = persistent.share_record(shares)
            shell = Terminal(self)
            if source == "two":
                prompt = shell.expect(rb"\[y/N\]")
                for text in (str(self.workspace), "replacement", str(inputs / source), "/mnt/note", "read-only"):
                    self.assertIn(text, prompt)
                self.verify(0)
                shell.send("y")
            shell.shell()
            run_id = self.verify(1)
            self.assertNotIn(run_id, runs)
            runs.add(run_id)
            shell.command("test ! -e ~/saved")
            shell.command("test ! -e ~/installed && test ! -e ~/probe.deb")
            if source:
                shell.command("test -f /mnt/note && test -d /mnt/data")
                for target, path, host in (("/mnt/note", "/mnt/note", inputs / source),
                                           ("/mnt/data", "/mnt/data/item", data / "item")):
                    shell.command(f"awk -v target={target} -v mode={mode} "
                                  "'$5 == target {n++; "
                                  'if ($(NF-2) == "virtiofs" && index("," $6 ",", "," mode ",")) ok++} '
                                  "END {exit !(n == 1 && ok)}' /proc/self/mountinfo")
                    shell.command(f'test "$(< {path})" = {shlex.quote(host.read_text())}')
                    if mode == "ro":
                        shell.command(f"{CHECK_READ_ONLY} {path}")
                    else:
                        updated = f"{self.token}-{host.name}"
                        shell.command(f"printf %s {updated} > {path}")
                        self.assertEqual(host.read_text(), updated)
            else:
                shell.command('''awk '$5 == "/mnt/note" || $5 == "/mnt/data" {exit 1}' /proc/self/mountinfo''')
                shell.command("test ! -s /mnt/note && test ! -e /mnt/data/item")
            shell.exit()
            self.verify(0)

    def test_linked_known_hosts_across_fresh_workspaces(self):
        source = self.home / "hosts"
        source.touch(mode=0o644)
        source.write_text(self.token)
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir(mode=0o700)
        link.symlink_to("../hosts")
        destination = "/home/sandbox/.ssh/known_hosts"
        shares = capture_shares({}, ["bash"], self.workspace, use_config=True)
        self.assertEqual(shares.mounts, (BindMount(str(source), destination, "file"),))
        self.expected_shares = persistent.share_record(shares)

        first = Terminal(self).shell()
        self.verify(1)
        first.command(f'cp {destination} ~/saved && test "$(< ~/saved)" = {self.token}')
        first.command(f"{CHECK_READ_ONLY} {destination}")
        first.exit()
        original = self.verify(0)

        other = self.home / "other"
        shutil.copy(source, other)
        link.unlink()
        link.symlink_to(other)
        refused = run(*CLI, cwd=self.workspace, check=False)
        self.assertGreater(refused.returncode, 0)
        self.assertIn("replacement", refused.stderr)
        self.assertEqual(self.verify(0), original)

        link.unlink()
        link.symlink_to(source)
        current = capture_shares({}, ["bash"], self.workspace, use_config=True)
        self.assertEqual(current.mounts, shares.mounts)
        self.expected_shares = persistent.share_record(current)
        resumed = Terminal(self)
        self.assertIn("replac", resumed.expect(rb"\[y/N\]"))
        resumed.send("y")
        resumed.shell()
        self.verify(1)
        resumed.command(f'test ! -e ~/saved && test "$(< {destination})" = {self.token}')
        resumed.exit()
        self.verify(0)

    def test_linked_skill_preserves_guest_links(self):
        source = self.home / "content"
        source.mkdir(mode=0o755)
        guide = source / "guide"
        guide.touch(mode=0o644)
        guide.write_text(self.token)
        (source / "SKILL.md").symlink_to("guide")
        (self.home / "outside").write_text("unshared")
        (source / "external").symlink_to("../outside")
        self.assertEqual((source / "external").read_text(), "unshared")
        (source / "workspace").symlink_to("/workspace")
        skill = self.home / ".claude/skills/example"
        skill.parent.parent.mkdir(mode=0o700)
        skill.parent.mkdir(mode=0o700)
        skill.symlink_to(source)

        # Ubuntu launches Bash. Select the synthetic skill without changing the image or running Claude.
        shares = capture_shares({}, ["claude"], self.workspace, use_config=True)
        destination = "/home/sandbox/.claude/skills/example"
        self.assertEqual(shares.mounts, (BindMount(str(source), destination, "directory"),))
        self.assertFalse(shares.forward_agent)
        # Use the approved source as a read-only share with Ubuntu's Bash command.
        destination = "/mnt/skill"
        entries = [{"source": "~/.claude/skills/example", "target": destination}]
        self.config.write_text(DEFAULTS + f"share: {json.dumps(entries)}\n")
        selected = capture_shares({"share": entries}, ["bash"], self.workspace, use_config=True)
        self.assertEqual(selected.mounts, (BindMount(str(source), destination, "directory", writable=False),))
        self.expected_shares = persistent.share_record(selected)
        shell = Terminal(self).shell()
        self.verify(1)
        shell.command(f"cd {destination}")
        shell.command('test "$(readlink SKILL.md)" = guide')
        shell.command('test "$(readlink external)" = ../outside && test ! -e external')
        shell.command("cp SKILL.md workspace/probe")
        shell.command(f"{CHECK_READ_ONLY} SKILL.md")
        shell.exit()
        self.verify(0)
        self.assertEqual((self.workspace / "probe").read_text(), self.token)

    def test_project_egress_controls_gateway_dns_without_mac_network_settings(self):
        self.config.write_text("trust_host_cas: false\n")
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("network: {default: deny}\n")
        # Open the gateway's TCP listener without sending a DNS query off the Mac.
        connect = "timeout 3 bash -c ': </dev/tcp/192.168.127.1/53'"
        first = Terminal(self).shell()
        original = self.verify(1)
        first.command(f"{connect}; test $? = 124")

        project.write_text("network: {default: deny, rules: [{allow: 192.168.127.1}]}\n")
        restart = self.changed(1, changes=("+Outbound: allow 192.168.127.1",))
        restart.send("1")
        self.warning(restart, 1, "Restart Workspace and apply changes? [y/N]")
        first.command(f"{connect}; test $? = 124")
        restart.send("y")
        restart.shell()
        first.finish()
        self.assertNotEqual(self.verify(1), original)
        restart.command(connect)
        restart.exit()
        self.verify(0)

    def test_reverse_under_default_deny(self):
        shell = Terminal(self, "-r", self.first.server_port).shell()
        self.verify(1)
        shell.command("getent ahostsv4 host.sbx | grep -q '^192[.]168[.]127[.]1 '")
        self.reverse(shell, self.first, True)
        self.reverse(shell, self.second, False)
        self.reverse(shell, self.second, False, "192.168.127.1")
        self.reverse(shell, self.first, False, LOOPBACK)
        shell.exit()
        self.verify(0)

    def test_join_and_restart_with_two_processes(self):
        port = free_port()
        first = Terminal(self, "-f", port, "-r", self.first.server_port).shell()
        original = self.verify(1)
        first.command(f"printf %s {self.token} > ~/saved && cp /proc/sys/kernel/random/boot_id ~/boot "
                      "&& cp ~/boot /workspace/previous-boot")
        self.reverse(first, self.first, True)
        self.closed(port)
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        peer.command("cmp ~/boot /proc/sys/kernel/random/boot_id")
        self.reverse(peer, self.first, True)
        self.listen(peer, port)
        self.forwarded(port)
        first.exit()
        self.assertEqual(self.verify(1), original)
        self.forwarded(port)
        self.reverse(peer, self.first, True)

        args = ("-r", self.second.server_port)
        changes = (f"-Forward TCP {port}", f"+Reverse TCP {self.second.server_port}")
        self.changed(1, *args, changes=changes).reject()
        self.assertEqual(self.verify(1), original)
        decline = self.changed(1, *args)
        decline.send("1")
        question = "Restart Workspace and apply changes? [y/N]"
        self.warning(decline, 1, question)
        decline.reject()
        self.assertEqual(self.verify(1), original)
        self.reverse(peer, self.first, True)
        self.reverse(peer, self.second, False)
        self.forwarded(port)
        ongoing = self.changed(1, *args)
        ongoing.send("2")
        ongoing.shell()
        self.assertEqual(self.verify(2), original)
        self.reverse(ongoing, self.first, True)
        self.reverse(ongoing, self.second, False)

        restart = self.changed(2, *args)
        restart.send("1")
        self.warning(restart, 2, question)
        self.assertEqual(self.verify(2), original)
        peer.command('kill -0 "$service"')
        ongoing.command("true")
        restart.send("y")
        restart.shell()
        peer.finish()
        ongoing.finish()
        self.assertNotEqual(self.verify(1), original)
        restart.command("test ! -e ~/saved")
        restart.command('test ! -e ~/boot && read -r previous < /workspace/previous-boot && '
                        'read -r current < /proc/sys/kernel/random/boot_id && '
                        'test -n "$previous" && test -n "$current" && test "$previous" != "$current"')
        restart.command(f"curl -q --noproxy '*' --max-time 3 http://127.0.0.1:{port}/; test $? = 7")
        self.listen(restart, port)
        self.reverse(restart, self.first, False)
        self.reverse(restart, self.second, True)
        self.closed(port, guest_listening=True)
        restart.exit()
        self.verify(0)

    def test_workspace_restart_reviews_project_mount_and_port_with_two_processes(self):
        source = self.home / "note"
        source.write_text("shared")
        first = Terminal(self).shell()
        first.command(f"printf %s {self.token} > ~/saved")
        original = self.verify(1)
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        port = self.first.server_port
        project = self.workspace / ".sbx/config.yaml"
        settings = f"share: [~/note]\nnetwork: {{reverse: [{port}]}}\n"
        project.write_text(settings)
        changes = ("+Mac file (read-only)", str(source), "/home/sandbox/note", f"+Reverse TCP {port}")
        current = self.changed(2, changes=changes)
        current.send("2")
        current.shell()
        self.assertEqual(self.verify(3), original)
        current.command("test ! -e ~/note")
        self.reverse(current, self.first, False)
        current.exit()

        def review():
            terminal = self.changed(2, changes=changes)
            terminal.send("1")
            question = "Restart Workspace and grant this access until the Workspace stops? [y/N]"
            prompt = self.warning(terminal, 2, question)
            for text in (self.disk, "one new Process", "read-only", str(source),
                         "/home/sandbox/note", f"Reverse TCP {port}"):
                self.assertIn(text, prompt)
            self.assertEqual(self.verify(2), original)
            return terminal

        review().reject()
        self.assertEqual(self.verify(2), original)
        first.command("test ! -e ~/note")
        self.reverse(peer, self.first, False)
        restart = review()
        restart.send("y")
        restart.shell()
        first.finish()
        peer.finish()
        shares = capture_shares({"share": ["~/note"]}, ["bash"], self.workspace, use_config=True)
        self.expected_shares = persistent.share_record(shares)
        new_run = self.verify(1)
        self.assertNotEqual(new_run, original)
        restart.command('test ! -e ~/saved && test "$(< ~/note)" = shared')
        restart.command(f"{CHECK_READ_ONLY} ~/note")
        self.reverse(restart, self.first, True)

        project.write_text("share: []\n")
        revoked = Terminal(self)
        prompt = revoked.expect(rb"Choice \[3\]:")
        self.assertIn("-Mac file (read-only)", prompt)
        self.assertNotIn("Continue with current settings", prompt)
        revoked.reject("2")
        self.assertEqual(self.verify(1), new_run)
        restart.exit()
        self.verify(0)
        project.write_text(settings)
        reopen = Terminal(self)
        prompt = reopen.expect(rb"Allow this access until the Workspace stops\? \[y/N\]")
        self.assertIn(str(source), prompt)
        self.assertIn(f"Reverse TCP {port}", prompt)
        reopen.reject()
        self.verify(0)

    def test_guest_files_and_aliases_do_not_survive_a_mount_restart(self):
        (self.home / "note").write_text("host")
        first = Terminal(self).shell()
        original = self.verify(1)
        first.command(f"printf %s {self.token} > ~/note && ln -s /mnt/pending ~/alias")
        self.config.write_text(DEFAULTS + "share: [~/note]\n")
        restart = self.changed(1, changes=("+Mac file (read-only)", "/home/sandbox/note"))
        restart.send("1")
        self.warning(restart, 1, "Restart Workspace and apply changes? [y/N]")
        self.assertEqual(self.verify(1), original)
        restart.send("y")
        restart.shell()
        first.finish()
        shares = capture_shares({"share": ["~/note"]}, ["bash"], self.workspace, use_config=True)
        self.expected_shares = persistent.share_record(shares)
        self.assertNotEqual(self.verify(1), original)
        restart.command('test "$(< ~/note)" = host && test ! -L ~/alias')
        restart.command(f"{CHECK_READ_ONLY} ~/note")
        restart.exit()
        self.verify(0)

        target = {"source": "~/note", "target": "/mnt/pending"}
        self.config.write_text(DEFAULTS + "share: [{source: ~/note, target: /mnt/pending}]\n")
        self.expected_shares = persistent.share_record(capture_shares(
            {"share": [target]}, ["bash"], self.workspace, use_config=True,
        ))
        resumed = Terminal(self).shell()
        self.assertNotEqual(self.verify(1), original)
        resumed.command('test "$(< /mnt/pending)" = host && test ! -L ~/alias && test ! -e ~/note')
        resumed.exit()
        self.verify(0)
        self.assertEqual((self.home / "note").read_text(), "host")

    def test_cli_death_cleans_descendants_without_stopping_the_peer(self):
        first = Terminal(self).shell()
        original = self.verify(1)
        first.command('nohup sleep 300 </dev/null >/dev/null 2>&1 & printf "%s\\n" "$!" > ~/child.pid')
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        peer.command('read -r child < ~/child.pid && kill -0 "$child"')
        first.process.kill()
        first.finish(-9)
        self.assertTrue(self.wait_for_owner_cleanup(original, peer=True))
        self.assertEqual(self.verify(1), original)
        peer.command('! kill -0 "$child" 2>/dev/null && test ! -e "/proc/$child"')
        peer.exit()
        self.verify(0)

    def wait_for_owner_cleanup(self, original, *, peer=False):
        key, _ = persistent.project_identity(self.workspace)
        deadline = time.monotonic() + 60
        while True:
            with self.project_lock(key) as state:
                record = persistent.read_project(state, key)
                if record:
                    self.assertEqual(record["instance"]["id"], self.disk)
                if peer:
                    self.assertIsNotNone(record)
                    self.assertEqual(record["run_id"], original)
                    if len(record["processes"]) == 1:
                        persistent.require_live(state, record)
                        return True
                elif (not any(ownership._running(state, f"{role}-{original}") for role in ("watch", "reap"))
                      and not os.path.lexists(self.state / "operations" / f"{original}.sock")):
                    if record is None:
                        return True
                    if not record["run_id"]:
                        self.assertEqual(record["last_run"], original)
                    else:
                        self.assertEqual(record["run_id"], original)
                        self.assertEqual(len(record["processes"]), 1)
                        persistent.require_lost(state, record)
                        return False
            if time.monotonic() >= deadline:
                self.fail("the foreground monitor did not finish cleanup")
            time.sleep(0.1)

    def test_disk_recovery_and_exclusion_before_attachment(self):
        def refused(reason):
            with self.prevent_vm_changes():
                attempt = run(*CLI, cwd=self.workspace, check=False)
            self.assertGreater(attempt.returncode, 0)
            self.assertIn(reason, attempt.stderr)

        shell = Terminal(self).shell()
        original = self.verify(1)
        shell.command(f"printf %s {self.token} > ~/saved")
        lock = f"disk-{self.identity.st_dev}-{self.identity.st_ino}"
        with state_lock(lock, wait=False):
            refused(f"cannot lock ~/.sbx/state/locks/{lock}")
        self.assertEqual(self.verify(1), original)
        shell.process.terminate()
        self.assertEqual(shell.process.wait(timeout=15), 143)
        if not self.wait_for_owner_cleanup(original):
            self.assertEqual(self.target(), ("running", 1, original))
            self.verify_rows("recovery", None)
            refused(f"sbx stop --force {self.disk}")
            self.assertEqual(self.target(), ("running", 1, original))
            recover = Terminal(self, "stop", "--force", self.disk)
            prompt = recover.expect(re.escape(b"[y/N]"))
            self.assertIn("unseen jobs", prompt)
            self.assertEqual(self.target(), ("running", 1, original))
            recover.send("y")
            recover.finish(0)
        shell.finish(143)
        self.verify(0)
        resumed = Terminal(self).shell()
        self.assertNotEqual(self.verify(1), original)
        resumed.command("test ! -e ~/saved")
        resumed.exit()
        self.verify(0)

    def test_force_stop_discards_guest_changes_and_last_exit_releases_forward(self):
        first = Terminal(self, "-r", self.first.server_port).shell()
        first.command(f"printf %s {self.token} > ~/saved")
        original = self.verify(1)
        pending = self.force_stop(1)
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        pending.reject("y", "Workspace changed during confirmation")
        self.assertEqual(self.verify(2), original)
        self.reverse(peer, self.first, True)
        refused = run(*CLI, "stop", self.disk, cwd=self.workspace, check=False)
        self.assertGreater(refused.returncode, 0)
        self.assertIn("active Processes", refused.stderr)
        self.assertIn(f"sbx ps {self.disk}", refused.stderr)
        processes = self.inventory_json("ps", self.disk)
        self.assertEqual(len(processes), 2)
        self.assertEqual(len({row["process_id"] for row in processes}), 2)
        for row in processes:
            self.assertEqual((row["id"], row["state"]), (self.disk, "running"))
        self.assertIn(f"sbx stop {self.disk} --force", refused.stderr)
        self.force_stop(2).reject(self.disk[:-1])
        self.assertEqual(self.verify(2), original)
        first.command("true")
        peer.command("true")
        stop = self.force_stop(2)
        self.assertEqual(self.verify(2), original)
        stop.send("y")
        stop.finish(0)
        first.finish()
        peer.finish()
        self.verify(0)

        port = free_port()
        last = Terminal(self, "-r", self.first.server_port, "-f", port).shell()
        self.verify(1)
        last.command("test ! -e ~/saved")
        self.reverse(last, self.first, True)
        self.listen(last, port)
        self.forwarded(port)
        last.exit()
        self.verify(0)
        self.closed(port)

    def test_project_approval_and_guest_edits(self):
        default = self.endpoint()
        port = free_port()
        ports = [self.first.server_port, self.second.server_port]
        host = DEFAULTS + f"  reverse: [{default.server_port}]\n"
        self.config.write_text(host)
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        initial = f"network:\n  forward: [{port}]\n  reverse: {ports[:1]}\n"
        expanded = f"network:\n  forward: [{port}]\n  reverse: {ports}\n"
        project.write_text(initial)
        run("git", "init", "--template=", "-q", cwd=self.workspace)
        run("git", "add", "--", ".sbx/config.yaml", cwd=self.workspace)

        def check_settings(shell, expected):
            shell.command("git -c safe.directory=/workspace ls-files --error-unmatch -- .sbx/config.yaml")
            shell.command(f'test "$(< .sbx/config.yaml)" = {shlex.quote(expected.rstrip())}')
            shell.command(f"{CHECK_READ_ONLY} .sbx/config.yaml")
            shell.command(f"{CHECK_READ_ONLY} .sbx/new")
            shell.command(f"printf %s {self.token} > source")
            shell.command('''perl -e 'unlink ".sbx/config.yaml" and die "deleted";
                rename "source", ".sbx/config.yaml" and die "replaced";
                rename ".sbx", "moved" and die "renamed"' ''')
            self.assertEqual((self.workspace / "source").read_text(), self.token)
            self.assertEqual(project.read_text(), expected)
            self.assertFalse((project.parent / "new").exists())

        refused = run(*CLI, cwd=self.workspace, check=False)
        self.assertGreater(refused.returncode, 0)
        self.assertIn("require approval in a terminal", refused.stderr)
        self.approval(Terminal(self), port, ports[:1]).reject()
        self.assertIsNone(self.target())
        self.assertFalse(self.workspace_ids())

        start = self.approval(Terminal(self), port, ports[:1])
        start.send("y")
        start.shell()
        check_settings(start, initial)
        original = self.verify(1)
        self.listen(start, port)
        self.forwarded(port)
        self.reverse(start, self.first, True)
        self.reverse(start, self.second, False)
        self.reverse(start, default, False)
        peer = Terminal(self).shell()
        self.assertEqual(self.verify(2), original)
        self.reverse(peer, self.first, True)
        check_settings(peer, initial)
        peer.exit()

        project.write_text(expanded)
        self.reverse(start, self.second, False)
        refused = run(*CLI, cwd=self.workspace, check=False)
        self.assertGreater(refused.returncode, 0)
        self.assertIn("network policy changed", refused.stderr)
        ongoing = self.changed(1)
        ongoing.send("2")
        ongoing.shell()
        self.assertEqual(self.verify(2), original)
        self.reverse(ongoing, self.first, True)
        self.reverse(ongoing, self.second, False)
        self.reverse(start, self.second, False)
        ongoing.exit()
        stale = self.approval(self.changed(1), port, ports, restart=True)
        project.write_text(initial)
        stale.reject("y", "settings changed during launch")
        self.assertEqual(self.verify(1), original)
        self.reverse(start, self.first, True)
        self.reverse(start, self.second, False)
        self.forwarded(port)

        project.write_text(expanded)
        restart = self.approval(self.changed(1), port, ports, restart=True)
        self.assertEqual(self.verify(1), original)
        restart.send("y")
        restart.shell()
        start.finish()
        check_settings(restart, expanded)
        current = self.verify(1)
        self.assertNotEqual(current, original)
        self.reverse(restart, self.first, True)
        self.reverse(restart, self.second, True)
        self.reverse(restart, default, False)
        self.listen(restart, port)
        self.forwarded(port)
        self.config.write_text(host + "  rules:\n    - deny: '192.0.2.10'\n")
        self.changed(1, changes=("+Outbound: deny 192.0.2.10",)).reject()
        self.assertEqual(self.verify(1), current)
        self.reverse(restart, self.second, True)
        override = free_port()
        restart.exit()
        self.verify(0)
        self.closed(port)
        self.approval(Terminal(self), port, ports).reject()
        self.verify(0)

        shell = Terminal(self, "-r", self.second.server_port, "-f", override).shell()
        check_settings(shell, expanded)
        self.verify(1)
        self.reverse(shell, self.first, False)
        self.reverse(shell, self.second, True)
        self.reverse(shell, default, False)
        self.listen(shell, port)
        self.listen(shell, override)
        self.forwarded(override)
        self.closed(port, guest_listening=True)
        shell.exit()
        self.verify(0)
        self.closed(override)
        self.approval(Terminal(self, "-f", override), None, ports).reject()
        self.verify(0)
        self.assertFalse(self.workspace_ids())
