from contextlib import ExitStack, chdir, contextmanager
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sbx.runtime import ownership
from sbx.runtime.ownership import Ownership, Scope, check_lease, discard
from sbx.state import read_state, state_lock, write_state


RUN = Scope("sbx-p-" + "a" * 32, "sbx-r-" + "b" * 32)
FIRST = "c" * 32
SECOND = "d" * 32


def reconcile(scope, observe):
    home = Path.home()
    with state_lock("project") as state:
        owners = read_state(state, "workspaces", "owners")
        if not owners or scope != RUN:
            return False
        observed = {key: observe(state, key, proof).name for key, proof in owners.items()}
        write_state(state, "workspaces", "observed", {
            "watcher": os.getppid(), "reaper": os.getpid(), "owners": observed,
            "cwd": os.getcwd(), "path": os.environ["PATH"], "isolated": sys.flags.isolated,
            "extras": sorted(os.environ.keys() & {"PYTHONPATH", "SSH_AUTH_SOCK", "SECRET"}),
        })
        if (home / "fail-all").exists():
            raise OSError("synthetic reconciliation failure")
        if (home / "interrupt-live").exists():
            (home / "interrupt-live").unlink()
            os.kill(os.getpid(), signal.SIGKILL)
        if (home / "interrupt-cleanup").exists() and set(observed.values()) == {"LOST"}:
            (home / "interrupt-cleanup").rename(home / "interrupted")
            os.kill(os.getpid(), signal.SIGKILL)
        return not (home / "main-exited").exists()


def admit(resources, process=FIRST, **options):
    with state_lock("project") as state:
        proof = resources.enter_context(ownership.foreground(
            state, RUN, process, entrypoint=Path(__file__).resolve(), **options,
        ))
        owners = read_state(state, "workspaces", "owners") or {}
        owners[process] = proof
        write_state(state, "workspaces", "owners", owners)
        return proof


if __name__ == "__main__":
    home = Path.home()
    if sys.argv[1] == "client":
        with ExitStack() as resources:
            admit(resources, SECOND, terminal=0 if os.isatty(0) else None)
            for fd in (0, 1, 2):
                os.close(fd)
            (home / "client-ready").touch()
            signal.pause()
        sys.exit(0)
    (home / f"started-{os.getpid()}").touch()
    try:
        ownership.serve(reconcile)
    finally:
        (home / f"finished-{os.getpid()}").touch()


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.state = self.enterContext(state_lock("project"))

    def test_rejects_invalid_scope_and_process_identifiers_before_creating_files(self):
        for vm, generation in (("", RUN.generation), (RUN.vm_id, RUN.vm_id), (RUN.vm_id, "../other")):
            with self.subTest(vm=vm, generation=generation), self.assertRaises(ValueError):
                Scope(vm, generation)
        for process in ("", SECOND.upper(), "../other"):
            with self.subTest(process=process), self.assertRaises(ValueError), ownership._lease(self.state, RUN, process):
                self.fail("created an invalid process lease")
        self.assertIs(check_lease(self.state, RUN, "../other", {}), Ownership.UNKNOWN)

    def test_only_matching_private_evidence_can_show_liveness_or_loss(self):
        with ownership._lease(self.state, RUN, FIRST) as proof, ownership._lease(self.state, RUN, SECOND):
            for scope, process, evidence in (
                (Scope("sbx-p-" + "e" * 32, RUN.generation), FIRST, proof),
                (Scope(RUN.vm_id, "sbx-r-" + "e" * 32), FIRST, proof),
                (RUN, SECOND, proof),
                (RUN, FIRST, {**proof, "token": "0" * 64}),
                (RUN, FIRST, {}),
            ):
                with self.subTest(scope=scope, process=process):
                    self.assertIs(check_lease(self.state, scope, process, evidence), Ownership.UNKNOWN)
                    with self.assertRaises(OSError):
                        discard(self.state, scope, process, evidence)
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.LIVE)
            path = self.home / ".sbx/state" / "operations" / ownership._name(FIRST)
            original = path.with_suffix(".old")
            path.rename(original)
            path.symlink_to(original)
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)
            path.unlink()
            path.write_bytes(original.read_bytes())
            path.chmod(0o600)
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)
            with self.assertRaises(OSError):
                discard(self.state, RUN, FIRST, proof)
            original.replace(path)
            path.chmod(0o644)
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)
            path.chmod(0o600)
            path.write_bytes(b"damaged")
        self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)

    def test_signed_device_preserves_terminal_identity(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        fstat = os.fstat
        terminal = SimpleNamespace(st_dev=-23, st_ino=17, st_rdev=5)

        def terminal_stat(fd):
            return terminal if fd == slave else fstat(fd)

        with patch.object(os, "fstat", terminal_stat), ownership._lease(self.state, RUN, FIRST, slave) as proof:
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.LIVE)
            terminal.st_dev = 23
            with ownership._lease(self.state, RUN, SECOND, slave) as other:
                self.assertNotEqual(proof["terminal"], other["terminal"])

    def test_malformed_terminal_cannot_prove_ownership(self):
        with ownership._lease(self.state, RUN, FIRST) as proof:
            path = self.home / ".sbx/state" / "operations" / ownership._name(FIRST)
            prefix = path.read_bytes()
            for terminal in ("-0:2:3", "-01:2:3", "+1:2:3", "1:-2:3", "1:2:-3", "-1:2:3x"):
                with self.subTest(terminal=terminal):
                    path.write_bytes(prefix + terminal.encode())
                    invalid = {**proof, "terminal": terminal}
                    self.assertIs(check_lease(self.state, RUN, FIRST, invalid), Ownership.UNKNOWN)
                    with self.assertRaises(OSError):
                        discard(self.state, RUN, FIRST, invalid)

    def test_failed_lease_persistence_leaves_no_unpublished_owner(self):
        (self.home / ".sbx/state/operations").mkdir(mode=0o700, exist_ok=True)
        with patch.object(os, "fsync", side_effect=OSError("lease not durable")):
            with self.assertRaisesRegex(OSError, "lease not durable"), ownership._lease(self.state, RUN, FIRST):
                self.fail("published an undurable lease")
        self.assertFalse(os.path.lexists(self.home / ".sbx/state/operations" / ownership._name(FIRST)))

    def test_redirected_operation_directory_cannot_authorize_or_remove_a_lease(self):
        operations = self.home / ".sbx/state/operations"
        with ownership._lease(self.state, RUN, FIRST) as proof:
            original = operations.rename(self.home / "saved")
            operations.symlink_to(original)
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)
            with self.assertRaises(OSError):
                discard(self.state, RUN, FIRST, proof)
            self.assertTrue((original / ownership._name(FIRST)).is_file())

    def test_lease_creation_rejects_an_exposed_operation_directory(self):
        operations = self.home / ".sbx/state/operations"
        operations.mkdir(exist_ok=True)
        operations.chmod(0o755)
        with self.assertRaises(OSError), ownership._lease(self.state, RUN, FIRST):
            self.fail("published a lease in an exposed directory")
        self.assertEqual(list(operations.iterdir()), [])

    def test_only_the_cli_holds_a_lifetime_lease(self):
        with ownership._lease(self.state, RUN, FIRST) as proof:
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.LIVE)
            with self.assertRaises(FileExistsError), ownership._lease(self.state, RUN, FIRST):
                self.fail("a second CLI acquired the same process ID")
            child = subprocess.Popen(
                [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                close_fds=False, stdin=subprocess.PIPE,
            )
        with child:
            self.assertIsNone(child.poll())
            self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.LOST)
        discard(self.state, RUN, FIRST, proof)
        self.assertIs(check_lease(self.state, RUN, FIRST, proof), Ownership.UNKNOWN)


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.addCleanup(self.finish)
        self.resources = self.enterContext(ExitStack())

    def wait_for(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if result := condition():
                return result
            time.sleep(0.02)
        self.fail(f"timeout: {self.snapshot()}")

    def snapshot(self):
        with state_lock("project") as state:
            return read_state(state, "workspaces", "observed") or {}

    def finish(self):
        (self.home / "main-exited").touch()
        if watcher := self.snapshot().get("watcher"):
            self.wait_for((self.home / f"finished-{watcher}").exists)

    def start_client(self, stdin=subprocess.DEVNULL):
        child = self.enterContext(subprocess.Popen(
            [sys.executable, "-I", "-B", Path(__file__).resolve(), "client"],
            stdin=stdin, stdout=subprocess.DEVNULL, start_new_session=True,
        ))
        self.addCleanup(child.kill)
        self.wait_for(lambda: child.poll() is not None or (self.home / "client-ready").exists())
        self.assertIsNone(child.poll())
        return child

    def test_two_owners_share_one_monitor_and_killing_one_only_loses_that_process(self):
        admit(self.resources)
        initial = self.wait_for(self.snapshot)
        child = self.start_client()
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LIVE"})
        child.kill()
        self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LOST"})
        self.assertEqual(self.snapshot()["reaper"], initial["reaper"])
        self.assertEqual({p.name for p in self.home.glob("started-*")},
                         {f"started-{initial[role]}" for role in ("watcher", "reaper")})

    def test_watcher_replaces_a_killed_reaper_during_cleanup_after_the_last_cli_died(self):
        child = self.start_client()
        first = self.wait_for(self.snapshot)
        self.assertEqual(first["owners"], {SECOND: "LIVE"})
        (self.home / "interrupt-cleanup").touch()
        child.kill()
        self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
        self.wait_for((self.home / "interrupted").exists)
        self.wait_for(lambda: self.snapshot()["reaper"] != first["reaper"]
                      or (self.home / f"finished-{first['watcher']}").exists())
        replacement = self.snapshot()
        self.assertNotEqual(replacement["reaper"], first["reaper"])
        self.assertEqual(replacement["watcher"], first["watcher"])
        self.assertEqual(replacement["owners"], {SECOND: "LOST"})

    def test_replacement_restores_terminal_monitor_and_preserves_uncertain_owners(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        try:
            admit(self.resources, terminal=slave)
            admit(self.resources, SECOND)
            with state_lock("project") as state:
                owners = read_state(state, "workspaces", "owners")
                owners["0" * 32] = {}
                write_state(state, "workspaces", "owners", owners)
            expected = {FIRST: "LIVE", SECOND: "LIVE", "0" * 32: "UNKNOWN"}
            self.wait_for(lambda: self.snapshot().get("owners") == expected)
            first = self.snapshot()
            (self.home / "interrupt-live").touch()
            self.wait_for(lambda: self.snapshot()["reaper"] != first["reaper"])
            self.wait_for(lambda: self.snapshot()["owners"] == expected)
            os.write(master, b"still attached\n")
            self.assertTrue(select.select([slave], [], [], 1)[0])
            self.assertEqual(os.read(slave, 100), b"still attached\n")
        finally:
            os.close(master)
        self.wait_for(lambda: self.snapshot()["owners"] == {**expected, FIRST: "LOST"})

    def test_missing_watcher_blocks_further_admission_without_releasing_live_peers(self):
        proof = admit(self.resources)
        first = self.wait_for(self.snapshot)
        with state_lock("project") as state:
            (self.home / ".sbx/state/locks" / f"watch-{RUN.generation}.lock").unlink()
            with self.assertRaises(OSError), ownership.foreground(
                state, RUN, SECOND, entrypoint=Path(__file__).resolve(),
            ):
                self.fail("admitted a new process without a verified watcher")
            self.assertIs(check_lease(state, RUN, FIRST, proof), Ownership.LIVE)
        self.assertEqual(self.snapshot()["reaper"], first["reaper"])

    def test_repeated_reaper_failure_ends_the_watcher_without_releasing_the_owner(self):
        proof = admit(self.resources)
        initial = self.wait_for(self.snapshot)
        trigger = self.home / "fail-all"
        trigger.touch()
        self.addCleanup(trigger.unlink)
        self.wait_for((self.home / f"finished-{initial['watcher']}").exists)
        final = self.snapshot()
        self.assertNotEqual(initial["reaper"], final["reaper"])
        self.assertEqual(initial["watcher"], final["watcher"])
        with state_lock("project") as state:
            self.assertIs(check_lease(state, RUN, FIRST, proof), Ownership.LIVE)

    def test_pty_loss_does_not_require_the_owning_cli_to_be_scheduled(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        try:
            child = self.start_client(slave)
            child.send_signal(signal.SIGSTOP)
            self.assertTrue(os.WIFSTOPPED(os.waitpid(child.pid, os.WUNTRACED)[1]))
            admit(self.resources)
            self.wait_for(lambda: self.snapshot().get("owners") == {FIRST: "LIVE", SECOND: "LIVE"})
        finally:
            os.close(master)
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LOST"})
        self.assertIsNone(child.poll())

    def test_never_passes_pipes_or_a_pty_master_as_terminal_monitors(self):
        with ExitStack() as resources:
            reader, writer = os.pipe()
            master, slave = os.openpty()
            for fd in (reader, writer, master, slave):
                resources.callback(os.close, fd)
            for process, fd in ((FIRST, reader), (SECOND, master)):
                with self.subTest(fd=fd), self.assertRaises(OSError):
                    admit(self.resources, process, terminal=fd)
        self.assertFalse(self.snapshot())

    def test_actual_pty_hangup_while_the_cli_and_its_lease_are_live(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, slave)
        try:
            proof = admit(self.resources, terminal=slave)
            self.assertEqual(self.wait_for(self.snapshot)["owners"], {FIRST: "LIVE"})
            os.write(master, b"unread\n")
            admit(self.resources, SECOND)
            self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LIVE"})
            self.assertTrue(select.select([slave], [], [], 1)[0])
            self.assertEqual(os.read(slave, 100), b"unread\n")
        finally:
            os.close(master)
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LOST", SECOND: "LIVE"})
        with state_lock("project") as state:
            self.assertIs(check_lease(state, RUN, FIRST, proof), Ownership.LIVE)

    def test_discards_the_monitor_fd_when_the_process_retires_before_its_peer(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        admit(self.resources, SECOND)
        with ExitStack() as owner:
            owner.callback(os.close, slave)
            proof = admit(owner, terminal=slave)
            self.wait_for(lambda: self.snapshot().get("owners") == {FIRST: "LIVE", SECOND: "LIVE"})
        with state_lock("project") as state:
            owners = read_state(state, "workspaces", "owners")
            del owners[FIRST]
            write_state(state, "workspaces", "owners", owners)
            discard(state, RUN, FIRST, proof)
        self.wait_for(lambda: self.snapshot()["owners"] == {SECOND: "LIVE"})
        poll = select.poll()
        poll.register(master, select.POLLHUP)
        self.assertTrue(any(events & select.POLLHUP for _, events in poll.poll(1500)))

    def test_registration_requires_the_matching_vm_and_per_process_secret(self):
        admit(self.resources)
        initial = self.wait_for(self.snapshot)
        stale = Scope("sbx-p-" + "f" * 32, RUN.generation)
        real_lease = ownership._lease

        @contextmanager
        def wrong_token(*args):
            with real_lease(*args) as proof:
                yield {**proof, "token": "0" * 64}

        for index, (scope, lease) in enumerate(((stale, real_lease), (RUN, wrong_token))):
            with self.subTest(scope=scope), state_lock("project") as state, patch.object(ownership, "_lease", lease):
                with self.assertRaises(OSError), ownership.foreground(
                    state, scope, f"{index:032x}", entrypoint=Path(__file__).resolve(),
                ):
                    self.fail("registered an unauthenticated process")
        admit(self.resources, SECOND)
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LIVE"})
        self.assertEqual(self.snapshot()["reaper"], initial["reaper"])

    def test_partial_or_unauthenticated_control_traffic_cannot_disrupt_an_owner(self):
        admit(self.resources)
        initial = self.wait_for(self.snapshot)
        for request in (b"short", b"/" * 64, FIRST.encode() + bytes(64)):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                ownership._connect(client, RUN)
                client.sendall(request)
        admit(self.resources, SECOND)
        self.wait_for(lambda: self.snapshot()["owners"] == {FIRST: "LIVE", SECOND: "LIVE"})
        self.assertEqual(initial["reaper"], self.snapshot()["reaper"])

    def test_failed_startup_cannot_admit_or_leave_an_unregistered_lease(self):
        with state_lock("project") as state:
            with self.assertRaises(OSError), ownership.foreground(
                state, RUN, FIRST, entrypoint=self.home / "missing.py",
            ):
                self.fail("admitted without supervision")
            self.assertFalse(os.path.lexists(self.home / ".sbx/state/operations" / ownership._name(FIRST)))

    def test_rejects_relative_entrypoints_and_path_injection(self):
        for index, (entrypoint, tools) in enumerate((
            (Path("worker.py"), ()),
            (Path(__file__).resolve(), (Path("runtime"),)),
            (Path(__file__).resolve(), (self.home / "bin:./other/tool",)),
        )):
            with self.subTest(entrypoint=entrypoint, tools=tools), state_lock("project") as state:
                with self.assertRaises(ValueError), ownership.foreground(
                    state, RUN, f"{index:032x}", entrypoint=entrypoint, executables=tools,
                ):
                    self.fail("accepted an unsafe monitor launch path")
        self.assertFalse(list(self.home.glob("started-*")))

    def test_private_control_socket_with_a_long_home_directory(self):
        self.home /= "synthetic-home-" * 10
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)
        admit(self.resources)
        snapshot = self.wait_for(self.snapshot)
        self.assertEqual(snapshot["owners"], {FIRST: "LIVE"})
        self.assertEqual(snapshot["cwd"], "/")
        self.assertTrue((self.home / ".sbx/state/operations" / f"{RUN.generation}.sock").is_socket())

    def test_armed_before_admission_and_polls_guest_exit_while_cli_still_live(self):
        (self.home / "sbx.py").write_text("raise ImportError('untrusted workspace')")
        (self.home / "sitecustomize.py").write_text("open('injected', 'w').close()")
        tool = self.home / "bin/container"
        with chdir(self.home), patch.dict(os.environ, PYTHONPATH=str(self.home), SSH_AUTH_SOCK="fake", SECRET="secret"):
            proof = admit(self.resources, executables=(tool,))
            started = {path.name for path in self.home.glob("started-*")}
        snapshot = self.wait_for(self.snapshot)
        self.assertNotEqual(snapshot["watcher"], os.getpid())
        self.assertEqual(started, {f"started-{snapshot[role]}" for role in ("watcher", "reaper")})
        self.assertEqual(snapshot["owners"], {FIRST: "LIVE"})
        self.assertEqual(snapshot["cwd"], "/")
        self.assertIn(str(tool.parent), snapshot["path"].split(os.pathsep))
        self.assertTrue(snapshot["isolated"])
        self.assertFalse(snapshot["extras"])
        self.assertFalse((self.home / "injected").exists())
        self.finish()
        with state_lock("project") as state:
            self.assertIs(check_lease(state, RUN, FIRST, proof), Ownership.LIVE)
