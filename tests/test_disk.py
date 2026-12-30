from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount, Instance
from sbx.runtime.disk import Disk
from sbx.runtime.workspace import Workspace, provision, require_detached
from sbx.state import state_lock
from test_runtime_shares import WORKSPACE, inspection


SANDBOX = "sbx-p-" + "a" * 32
GENERATION = {
    "stage": "sbx/ubuntu:" + "1" * 32,
    "identity": {"index": "sha256:" + "a" * 64, "manifest": "sha256:" + "b" * 64,
                 "layers": ["sha256:" + "c" * 64], "command": ["/bin/bash"]},
}
RUN = {"id": "sbx-r-" + "2" * 32, "token": "3" * 64, "project": "4" * 64}
INSTANCE = Instance(RUN["id"], RUN["token"], Path(WORKSPACE["source"]), GENERATION, RUN["project"])
CONTAINER = Path("/fake/container")


def inspected_run(state="stopped", mounts=None, ssh=False):
    if state == "absent":
        return subprocess.CompletedProcess([], 1, b"", f'Error: container not found: {RUN["id"]}\n'.encode())
    row = inspection([WORKSPACE] if mounts is None else mounts, state=state, ssh=ssh)
    config = row["configuration"]
    row["id"] = config["id"] = RUN["id"]
    config["labels"] = {"sbx.instance": RUN["token"], "sbx.project": RUN["project"]}
    config["image"]["reference"] = GENERATION["stage"]
    config["platform"]["variant"] = "v8"
    config["initProcess"]["environment"] = [
        "HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    ]
    config["mounts"].append({"type": {"block": {"format": "ext4", "cache": {"on": {}}, "sync": {"fsync": {}}}},
                             "source": str(Path.home().resolve() / ".sbx/runtime" / SANDBOX / "disk.ext4"),
                             "destination": "/run/sbx-data", "options": []})
    return response([row])


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")


class DiskTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home, SSH_AUTH_SOCK="sensitive"))
        self.enterContext(state_lock("test"))
        self.path = Path(home) / ".sbx/runtime" / SANDBOX / "disk.ext4"
        self.path.parent.parent.mkdir(mode=0o700)
        self.path.parent.mkdir(mode=0o700)
        self.lookup = self.enterContext(patch("shutil.which", return_value="/fake/sbx-runtime"))
        self.command = self.enterContext(patch("subprocess.run"))

    def make_disk(self):
        self.path.touch(mode=0o600)
        info = self.path.stat()
        return {"device": info.st_dev, "inode": info.st_ino}

    def test_create_translates_effective_access_then_confirms_stopped_backing_and_launch(self):
        identity = self.make_disk()
        disk = Disk(SANDBOX, **identity)
        hosts = BindMount("/folder/$(id)", "/home/sandbox/.ssh/known_hosts", "file")
        history = BindMount("/project/log", "/home/sandbox/.claude/projects/-workspace", "transcripts")
        extra = BindMount("/host/data", "/mnt/data", "directory", writable=False)
        output = BindMount("/host/out", "/mnt/out", "directory", writable=True)
        instance = replace(INSTANCE, mounts=(history, hosts, extra, output), forward_agent=True)
        mounts = [hosts.configuration(), WORKSPACE, history.configuration(),
                  extra.configuration(), output.configuration()]
        self.command.side_effect = [response({"state": "stopped"}), response({"state": "stopped"}),
                                    inspected_run(mounts=mounts, ssh=True)]
        Workspace(CONTAINER, disk, instance).create()
        create, verify, inspect = self.command.call_args_list
        self.assertEqual([call.args[0][1] for call in (create, verify, inspect)],
                         ["workspace-create", "workspace-verify", "inspect"])
        self.assertFalse(create.kwargs.get("shell"))
        self.assertEqual(json.loads(create.kwargs["input"]), {
            "sandbox": SANDBOX, "disk": identity, "generation": GENERATION, "run": RUN,
            "workspace": WORKSPACE["source"], "ssh": True, "mounts": [
                {"source": mount.source, "destination": mount.destination, "kind": mount.kind, "writable": writable}
                for mount, writable in ((history, True), (hosts, False), (extra, False), (output, True))
            ],
        })
        unsafe = json.loads(inspected_run().stdout)
        unsafe[0]["configuration"]["readonlyPaths"] = []
        for created, checked, row in (("running", "stopped", inspected_run()), ("stopped", "stopped", response(unsafe)),
                                      ("stopped", "running", inspected_run("running")),
                                      ("stopped", "absent", inspected_run("absent"))):
            self.command.side_effect = [response({"state": created}), response({"state": checked}), row]
            with self.subTest(created=created, checked=checked), self.assertRaises(SystemExit):
                Workspace(CONTAINER, disk, INSTANCE).create()

    def test_inspect_requires_agreement_on_the_owner_backing_and_state(self):
        identity = self.make_disk()
        disk = Disk(SANDBOX, **identity)
        for state in ("running", "stopped", "absent"):
            with self.subTest(state=state):
                self.command.reset_mock()
                self.command.side_effect = [response({"state": state}), inspected_run(state)]
                self.assertEqual(Workspace(CONTAINER, disk, INSTANCE).inspect(), None if state == "absent" else state)
                verify, inspect = self.command.call_args_list
                self.assertEqual(verify.args[0][1], "workspace-verify")
                self.assertEqual(json.loads(verify.kwargs["input"]), {
                    "sandbox": SANDBOX, "disk": identity, "generation": GENERATION, "run": RUN,
                    "workspace": WORKSPACE["source"], "ssh": False, "mounts": [],
                })
                self.assertEqual(inspect.args[0], [CONTAINER, "inspect", RUN["id"]])
        foreign = json.loads(inspected_run().stdout)
        foreign[0]["configuration"]["labels"]["sbx.instance"] = "f" * 64
        for state, observed in (("running", inspected_run()), ("absent", inspected_run()),
                                ("stopped", inspected_run("absent")), ("stopped", inspected_run(mounts=[])),
                                ("stopped", response(foreign)), ("unknown", inspected_run("absent"))):
            self.command.side_effect = [response({"state": state}), observed]
            with self.subTest(state=state, observed=observed), self.assertRaises(SystemExit):
                Workspace(CONTAINER, disk, INSTANCE).inspect()

    def test_run_identity_must_be_complete_and_distinct_from_the_sandbox(self):
        disk = Disk(SANDBOX, **self.make_disk())
        self.command.return_value = response({"state": "absent"})
        for fields in ({"name": SANDBOX}, {"name": "sbx-r-123"}, {"token": "a" * 32}, {"token": "A" * 64},
                       {"project": None}, {"project": "g" * 64}, {"generation": None}):
            with self.subTest(fields=fields), self.assertRaises(SystemExit):
                Workspace(CONTAINER, disk, replace(INSTANCE, **fields)).inspect()
        self.command.assert_not_called()

    def test_only_the_pinned_generation_fields_may_be_sent(self):
        for generation in (None, {"stage": GENERATION["stage"]}, GENERATION | {"env": {"key": "sensitive"}},
                           GENERATION | {"identity": GENERATION["identity"] | {"private": "sensitive"}}):
            with self.subTest(generation=generation), self.assertRaises(SystemExit):
                provision(SANDBOX, generation)
        self.command.assert_not_called()

    def test_inspection_failure_does_not_disclose_service_details(self):
        disk = Disk(SANDBOX, **self.make_disk())
        for error in (subprocess.CompletedProcess([], 1, b"", b"sensitive"), OSError("sensitive")):
            self.command.side_effect = [response({"state": "absent"}), error]
            with self.subTest(error=error):
                with self.assertRaises(SystemExit) as failure:
                    Workspace(CONTAINER, disk, INSTANCE).inspect()
                self.assertNotIn("sensitive", str(failure.exception))

    def test_disk_must_still_match_after_container_inspection(self):
        disk = Disk(SANDBOX, **self.make_disk())

        def inspect(args, **kwargs):
            if args[1] == "workspace-verify":
                return response({"state": "stopped"})
            self.path.rename(self.path.with_name("original"))
            self.make_disk()
            return inspected_run()

        self.command.side_effect = inspect
        with self.assertRaises(SystemExit):
            Workspace(CONTAINER, disk, INSTANCE).inspect()

    def test_replaced_disk_invalidates_release_even_during_the_inventory_check(self):
        disk = Disk(SANDBOX, **self.make_disk())

        def replace_disk(*args, **kwargs):
            self.path.rename(self.path.with_name("original"))
            self.make_disk()
            return response({"state": "absent"})

        self.command.side_effect = replace_disk
        with self.assertRaises(SystemExit):
            require_detached(disk)
        with self.assertRaises(SystemExit):
            require_detached(disk)
        self.command.assert_called_once()

    def test_detached_requires_only_and_exactly_confirmed_absence(self):
        identity = self.make_disk()
        disk = Disk(SANDBOX, **identity)
        self.command.return_value = response({"state": "absent"})
        require_detached(disk)
        self.assertEqual(self.command.call_args.args[0][1], "workspace-detached")
        self.assertEqual(json.loads(self.command.call_args.kwargs["input"]), {"sandbox": SANDBOX, "disk": identity})
        for output in (b'{"state":"stopped"}', b'{"state":"running"}', b'{"state":"absent","extra":1}',
                       b'{"state":"running","state":"absent"}', b'"absent"', b""):
            self.command.return_value = subprocess.CompletedProcess([], 0, output, b"")
            with self.subTest(output=output), self.assertRaises(SystemExit):
                require_detached(disk)

    def test_provision_requires_a_full_persistent_id_before_invoking_the_helper(self):
        for name in (None, "abc123", "../" + SANDBOX, SANDBOX.upper(), SANDBOX + "\n", "sbx-r-" + "a" * 32):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                provision(name, GENERATION)
        self.command.assert_not_called()

    def test_unavailable_or_failed_helper_never_confirms_or_retries_provision(self):
        identity = self.make_disk()
        failed = subprocess.CompletedProcess([], 1, json.dumps(identity).encode(), b"sensitive")
        for outcome in (None, OSError("sensitive"), failed):
            with self.subTest(outcome=outcome):
                self.lookup.return_value = "/fake/sbx-runtime" if outcome else None
                self.command.reset_mock()
                self.command.side_effect = [outcome]
                with self.assertRaisesRegex(SystemExit, "sbx-runtime") as failure:
                    provision(SANDBOX, GENERATION)
                self.assertNotIn("sensitive", str(failure.exception))
                self.assertEqual(self.command.call_count, int(outcome is not None))
                self.assertEqual(self.path.stat().st_ino, identity["inode"])

    def test_provision_requires_exact_disk_evidence(self):
        identity = self.make_disk()
        valid = json.dumps(identity).encode()
        for output in (
            b"sensitive", b"null", b"[]", b"{}", b'{"device": 1,' + valid[1:], valid + b"{}",
            *(json.dumps(identity | fields).encode() for fields in (
                {"state": "absent"}, {"device": True}, {"inode": float(identity["inode"])},
                {"device": identity["device"] + 1}, {"inode": identity["inode"] + 1},
            )),
        ):
            self.command.return_value = subprocess.CompletedProcess([], 0, output, b"")
            with self.subTest(output=output):
                with self.assertRaises(SystemExit) as failure:
                    provision(SANDBOX, GENERATION)
                self.assertNotIn("sensitive", str(failure.exception))
        self.assertEqual(self.path.stat().st_ino, identity["inode"])

    def test_disk_rejects_unsafe_parents_even_when_the_file_identity_matches(self):
        disk = Disk(SANDBOX, **self.make_disk())
        for parent in self.path.parents[:3]:
            parent.chmod(0o777 if parent.name == ".sbx" else 0o755)
            with self.subTest(parent=parent, unsafe="mode"):
                with self.assertRaises(SystemExit):
                    disk.verify_file()
            parent.chmod(0o700)
            moved = parent.rename(parent.with_name("moved"))
            parent.symlink_to(moved)
            with self.subTest(parent=parent, unsafe="link"):
                with self.assertRaises(SystemExit):
                    disk.verify_file()
            parent.unlink()
            moved.rename(parent)
            disk.verify_file()

    def test_matching_identity_is_not_enough_for_an_unsafe_disk_file(self):
        self.command.return_value = response(self.make_disk())
        self.path.chmod(0o644)
        with self.assertRaises(SystemExit):
            provision(SANDBOX, GENERATION)
        self.path.chmod(0o600)
        other = self.path.with_name("alias")
        other.hardlink_to(self.path)
        with self.assertRaises(SystemExit):
            provision(SANDBOX, GENERATION)
        self.path.unlink()
        self.path.symlink_to(other)
        with self.assertRaises(SystemExit):
            provision(SANDBOX, GENERATION)
        self.assertTrue(self.path.is_symlink())

    def test_provision_returns_the_created_identity_and_keeps_request_private(self):
        def clone(*args, **kwargs):
            self.identity = self.make_disk()
            return response(self.identity)

        self.command.side_effect = clone
        disk = provision(SANDBOX, GENERATION)
        self.assertEqual(disk, Disk(SANDBOX, **self.identity))
        self.lookup.assert_called_once_with("sbx-runtime")
        call = self.command.call_args
        self.assertEqual(list(map(str, call.args[0])), ["/fake/sbx-runtime", "workspace-provision"])
        self.assertFalse(call.kwargs.get("shell"))
        self.assertEqual(call.kwargs["env"], {"HOME": str(Path.home())})
        self.assertEqual(json.loads(call.kwargs["input"]), {"sandbox": SANDBOX, "generation": GENERATION})
        self.assertEqual(call.kwargs["stdout"], subprocess.PIPE)
        self.assertIn(call.kwargs["stderr"], (subprocess.PIPE, subprocess.DEVNULL))
