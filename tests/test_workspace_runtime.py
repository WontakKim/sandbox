from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.image.trust import variant_key
from sbx.runtime import workspace
from sbx.runtime.container import BindMount, Instance
from sbx.runtime.disk import Disk, ProvisionRejected
from sbx.state import state_lock
from sbx.workspace import verification
from fixtures import simulate_owner
from image_fixture import image
from test_runtime_shares import WORKSPACE, inspection


CONTAINER = Path("/fake/container")
SANDBOX = "sbx-p-" + "a" * 32
GENERATION = {
    "stage": "sbx/ubuntu:" + "1" * 32,
    "identity": {"index": "sha256:" + "a" * 64, "manifest": "sha256:" + "b" * 64,
                 "layers": ["sha256:" + "c" * 64], "command": ["/bin/bash"]},
}
RUN = {"id": "sbx-r-" + "2" * 32, "token": "3" * 64, "project": "4" * 64}
OP = "5" * 32
TASK = "6" * 32
PROCESS = "7" * 32
SLOT = "8" * 32
IMAGE = {
    "stage": "sbx/tool:" + "9" * 32,
    "identity": {"index": f"sha256:{1:064x}", "manifest": f"sha256:{101:064x}",
                 "layers": ["sha256:" + "a" * 64, f"sha256:{201:064x}"], "command": ["/bin/bash"]},
}
# OCI ChainID of the two diff IDs above, as returned by containerd.
PARENT = "sha256:1fcf21cf38c0d38b1bc65201f980f1b008b89de73011d63c285587555e00100d"
UNIT = {"container": TASK, "slot": SLOT, "parent": PARENT, "pid": 42, "start": "250"}
HISTORY = BindMount("/host/logs", "/home/sandbox/.claude/projects/-workspace", "transcripts")
FILE = BindMount("/host/file", "/mnt/file", "file", writable=False)
ANCHOR = Instance(RUN["id"], RUN["token"], Path(WORKSPACE["source"]), GENERATION, RUN["project"], (HISTORY, FILE), True)
LAUNCH = {
    "workspace": WORKSPACE["source"], "ssh": True,
    "mounts": [{"source": HISTORY.source, "destination": HISTORY.destination, "kind": "transcripts", "writable": True},
               {"source": FILE.source, "destination": FILE.destination, "kind": "file", "writable": False}],
}


def response(data):
    return subprocess.CompletedProcess([], 0, json.dumps(data).encode(), b"")


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home, SECRET="sensitive"))
        self.enterContext(state_lock("test"))
        self.path = Path(home) / ".sbx/runtime" / SANDBOX / "disk.ext4"
        self.path.parent.parent.mkdir(mode=0o700)
        self.path.parent.mkdir(mode=0o700)
        self.path.touch(mode=0o600)
        info = self.path.stat()
        self.disk = Disk(SANDBOX, info.st_dev, info.st_ino)
        self.runtime = Path(home) / "sbx-runtime"
        self.enterContext(patch("shutil.which", return_value=str(self.runtime)))
        self.command = self.enterContext(patch("subprocess.run"))

    def test_anchor_requires_exact_managed_ubuntu_before_native_calls(self):
        self.command.return_value = response(self.disk.identity)
        for generation in (
            None, GENERATION | {"stage": "sbx/user:" + "a" * 32}, GENERATION | {"stage": "sbx/ubuntu:latest"},
            GENERATION | {"stage": "sbx/ubuntu:" + "A" * 32}, GENERATION | {"env": "sensitive"},
            *(GENERATION | {"identity": GENERATION["identity"] | fields} for fields in (
                {"manifest": "sha256:" + "A" * 64}, {"index": False}, {"layers": []}, {"layers": ["bad"]},
                {"command": ["/bin/bash", "-c", "sensitive"]}, {"unexpected": 1},
            )),
        ):
            with self.subTest(generation=generation), self.assertRaises(SystemExit):
                workspace.provision(SANDBOX, generation)
        self.command.assert_not_called()

    def test_verified_launch_images_without_vm_and_with_exact_running_owner(self):
        anchor = IMAGE | {"stage": GENERATION["stage"]}
        rows = {pin["stage"]: image(pin["stage"]) for pin in (anchor, IMAGE)}
        self.command.return_value = response({"images": rows})
        verification.verify_launch_images(SANDBOX, anchor, "tool", IMAGE)
        command, = self.command.call_args.args
        self.assertEqual(command, [self.runtime, "workspace-images"])
        self.assertEqual(json.loads(self.command.call_args.kwargs["input"]),
                         {"sandbox": SANDBOX, "generation": anchor, "workload": IMAGE})
        self.command.reset_mock()
        vm = workspace.Workspace(CONTAINER, self.disk, replace(ANCHOR, generation=anchor))
        snapshot = self.snapshot()
        snapshot["configuration"]["image"]["descriptor"]["digest"] = anchor["identity"]["index"]
        checked = {"state": "running", "images": rows, "instance": snapshot}
        self.command.return_value = response(checked)
        verification.verify_launch_images(SANDBOX, anchor, "tool", IMAGE, vm=vm)
        call, = self.command.call_args_list
        self.assertEqual(call.args[0], [self.runtime, "workspace-verify"])
        request = json.loads(call.kwargs["input"])
        self.assertEqual(request["disk"], self.disk.identity)
        self.assertEqual(request["run"], RUN)
        self.assertEqual(request["workload"], IMAGE)
        self.assertEqual(request["workspace"], str(ANCHOR.workspace))
        self.assertTrue(request["ssh"])
        self.assertEqual([m["source"] for m in request["mounts"]], [HISTORY.source, FILE.source])
        stopped = snapshot | {"status": snapshot["status"] | {"state": "stopped"}}
        for invalid in (checked | {"state": "stopped"}, checked | {"images": {}}, checked | {"instance": self.snapshot()},
                        checked | {"instance": stopped},
                        {"state": "running", "images": rows},
                        checked | {"images": rows | {IMAGE["stage"]: image(anchor["stage"])}},
                        checked | {"images": rows | {IMAGE["stage"]: image(IMAGE["stage"], 2)}}):
            self.command.return_value = response(invalid)
            with self.assertRaises(SystemExit):
                verification.verify_launch_images(SANDBOX, anchor, "tool", IMAGE, vm=vm)
        rows[IMAGE["stage"]]["variants"][0]["config"]["config"]["Env"].append("HOME=/workspace")
        self.command.return_value = response({"images": rows})
        with self.assertRaises(SystemExit):
            verification.verify_launch_images(SANDBOX, anchor, "tool", IMAGE)

    def test_verified_trust_variant_requires_matching_base_extra_layer_command_and_path(self):
        base = IMAGE | {"stage": GENERATION["stage"]}
        key = variant_key("ubuntu", base, RUN["token"])
        stage = f"sbx/sbx-trust:{key}-{OP}"
        parent = IMAGE["identity"]["layers"]
        for layers, command, path, accepted in (
            ([*parent, PARENT], ["/bin/bash"], "/usr/bin", True),
            (parent, ["/bin/bash"], "/usr/bin", False),
            ([PARENT, *parent], ["/bin/bash"], "/usr/bin", False),
            ([*parent, PARENT], ["/bin/bash"], "/bin", False),
            ([*parent, PARENT], ["/bin/sh"], "/usr/bin", False),
        ):
            trusted = {"stage": stage, "identity": IMAGE["identity"] | {"layers": layers, "command": command}}
            row = image(stage)
            config = row["variants"][0]["config"]
            config["rootfs"]["diff_ids"] = layers
            config["config"].update(Env=[f"PATH={path}", "HOME=/home/sandbox"], Cmd=command)
            self.command.return_value = response({"images": {base["stage"]: image(base["stage"]), stage: row}})
            with self.subTest(layers=layers, command=command, path=path):
                if accepted:
                    verification.verify_launch_images(SANDBOX, base, "ubuntu", trusted, base=base, trust=RUN["token"])
                    self.assertEqual(json.loads(self.command.call_args.kwargs["input"])["base"], base)
                    with self.assertRaises(SystemExit):
                        verification.verify_launch_images(SANDBOX, base, "ubuntu", trusted, base=base, trust=RUN["project"])
                else:
                    with self.assertRaises(SystemExit):
                        verification.verify_launch_images(SANDBOX, base, "ubuntu", trusted, base=base, trust=RUN["token"])

    def test_rejected_provision_is_distinct_from_unconfirmed_creation(self):
        for outcome, rejected in (
            (subprocess.CompletedProcess([], 1), True), (subprocess.CompletedProcess([], -9), False),
            (subprocess.TimeoutExpired("sensitive", 1), False), (response({"inode": True, "device": 1}), False),
        ):
            self.command.side_effect = [outcome]
            with self.subTest(outcome=outcome), self.assertRaises(SystemExit) as failure:
                workspace.provision(SANDBOX, GENERATION)
            self.assertEqual(isinstance(failure.exception, ProvisionRejected), rejected)
            self.assertNotIn("sensitive", str(failure.exception))

    def test_provision_confirms_blank_disk_with_private_native_request(self):
        self.command.return_value = response(self.disk.identity)
        self.assertEqual(workspace.provision(SANDBOX, GENERATION), self.disk)
        call = self.command.call_args
        self.assertEqual(call.args[0], [self.runtime, "workspace-provision"])
        self.assertEqual(json.loads(call.kwargs["input"]), {"sandbox": SANDBOX, "generation": GENERATION})
        self.assertEqual(call.kwargs["env"], {"HOME": str(Path.home())})
        self.assertGreater(call.kwargs["timeout"], 0)
        self.path.chmod(0o644)
        with self.assertRaises(SystemExit):
            workspace.provision(SANDBOX, GENERATION)

    def test_detached_requires_explicit_release_and_same_disk(self):
        self.command.return_value = response({"state": "absent"})
        workspace.require_detached(self.disk)
        call = self.command.call_args
        self.assertEqual(call.args[0], [self.runtime, "workspace-detached"])
        self.assertEqual(json.loads(call.kwargs["input"]), {"sandbox": SANDBOX, "disk": self.disk.identity})
        self.command.return_value = response({"state": "stopped"})
        with self.assertRaises(SystemExit):
            workspace.require_detached(self.disk)
        self.path.unlink()
        with self.assertRaises(SystemExit):
            workspace.require_detached(self.disk)
        self.assertEqual(self.command.call_count, 2)

    def snapshot(self, state="running"):
        block = {"format": "ext4", "cache": {"on": {}}, "sync": {"fsync": {}}}
        data = {"type": {"block": block}, "source": str(self.path.resolve()), "destination": "/run/sbx-data", "options": []}
        row = inspection([FILE.configuration(), WORKSPACE.copy(), HISTORY.configuration(), data], ssh=True, state=state)
        config = row["configuration"]
        row["id"] = config["id"] = RUN["id"]
        config["labels"] = {"sbx.instance": RUN["token"], "sbx.project": RUN["project"]}
        config["platform"]["variant"] = "v8"
        config["image"]["reference"] = "docker.io/" + GENERATION["stage"]
        config["initProcess"]["environment"] = [
            "HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        ]
        return row

    def guest(self, reply):
        self.reply = reply
        self.requests = []
        self.invocations = []
        self.command.side_effect = self.rpc
        return workspace.Workspace(CONTAINER, self.disk, ANCHOR)

    def rpc(self, command, **kwargs):
        self.assertGreater(kwargs["timeout"], 0)
        if command[1] in ("workspace-observe", "workspace-ack", "workspace-inventory"):
            request = json.loads(kwargs["input"])
            self.assertEqual(request["operation"], OP)
            self.assertEqual(request["disk"], self.disk.identity)
            self.assertEqual(request["run"], RUN)
            self.assertEqual(request["workspace"], str(ANCHOR.workspace))
            self.assertTrue(request["ssh"])
            self.assertEqual([mount["source"] for mount in request["mounts"]], [HISTORY.source, FILE.source])
            return response({"state": "acknowledged"}) if command[1] == "workspace-ack" else self.reply
        if command[1] == "workspace-invoke":
            self.assert_guarded()
            self.invocations.append(json.loads(kwargs["input"]))
            return response({"state": "completed"})
        if command[1] != "exec":
            return self.running(command, **kwargs)
        self.assertEqual(command[:8], [CONTAINER, "exec", "-i", "--user", "0:0", "--workdir", "/", ANCHOR.name])
        self.assert_guarded()
        if f"/opt/sbx/{OP}.json" in command:
            self.requests.append(json.loads(kwargs["input"]))
            self.assertIn("umask 077", command[13])
            return response({})
        self.assertIn(f"/opt/sbx/{OP}.reply", command)
        if "rm " in command[13]:
            return response({})
        self.assertIn("cat ", command[13])
        return self.reply

    def test_bootstrap_private_request_native_operation_then_exact_reply_until_acknowledged(self):
        vm = self.guest(response({"state": "ready"}))
        self.assertEqual(vm.bootstrap(OP), {"state": "ready"})
        self.assertEqual(self.requests, [{
            "action": "bootstrap", "generation": RUN["id"][6:], "ssh": True,
            "mounts": [{"destination": HISTORY.destination, "kind": "directory", "writable": True},
                       {"destination": FILE.destination, "kind": "file", "writable": False}],
        }])
        self.assertEqual(self.invocations, [{
            "sandbox": SANDBOX, "disk": self.disk.identity, "generation": GENERATION, "run": RUN, "operation": OP, **LAUNCH,
        }])
        self.assertEqual(vm.observe(OP, "bootstrap"), {"state": "ready"})
        self.assertEqual(self.command.call_args.args[0], [self.runtime, "workspace-observe"])
        self.assertFalse(any("rm " in str(c.args[0]) or "workspace-ack" in c.args[0] for c in self.command.call_args_list))
        vm.acknowledge(OP)
        self.assertEqual(self.command.call_args.args[0], [self.runtime, "workspace-ack"])
        self.assertEqual(len(self.invocations), 1)
        self.assertEqual(len(self.requests), 1)

    def test_interrupted_invocation_only_recovers_by_reading_saved_reply(self):
        vm = self.guest(response({"state": "ready"}))
        timeout = subprocess.TimeoutExpired("sensitive", 1)

        def interrupt(command, **kwargs):
            if command[1] == "workspace-invoke":
                self.invocations.append(json.loads(kwargs["input"]))
                raise timeout
            return self.rpc(command, **kwargs)

        self.command.side_effect = interrupt
        with self.assertRaises(workspace.Uncertain) as failure:
            vm.bootstrap(OP)
        self.assertNotIn("sensitive", str(failure.exception))
        for invalid in (response({"state": "ready", "extra": True}), response([]),
                        subprocess.CompletedProcess([], 1, b"", b"sensitive"),
                        subprocess.CompletedProcess([], 0, b'{"state":"error","state":"ready"}'),
                        subprocess.CompletedProcess([], 0, b' ' * (4 << 20) + b'{"state":"ready"}'),
                        subprocess.CompletedProcess([], 0, b"")):
            self.reply = invalid
            with self.subTest(status=invalid.returncode, size=len(invalid.stdout)), self.assertRaises(workspace.Uncertain):
                vm.observe(OP, "bootstrap")
        self.reply = response({"state": "ready"})
        self.assertEqual(vm.observe(OP, "bootstrap"), {"state": "ready"})
        self.assertEqual(len(self.invocations), 1)
        self.assertEqual(len(self.requests), 1)
        self.assertFalse(any("rm " in str(c.args[0]) for c in self.command.call_args_list))

    def test_ack_requires_explicit_native_confirmation(self):
        vm = self.guest(response({"state": "prepared"}))
        self.command.side_effect = None
        self.command.return_value = response({"state": "completed"})
        with self.assertRaises(SystemExit):
            vm.acknowledge(OP)
        self.assertEqual(self.command.call_args.args[0], [self.runtime, "workspace-ack"])

    def test_bad_operation_or_failed_transfer_never_submits(self):
        vm = self.guest(response({"state": "ready"}))
        for bad in (None, True, "../" + OP, "A" * 32, OP + "\n", OP[:-1]):
            with self.subTest(bad=bad), self.assertRaises(workspace.NotSubmitted):
                vm.bootstrap(bad)
            with self.assertRaises(SystemExit):
                vm.observe(bad, "bootstrap")
            with self.assertRaises(SystemExit):
                vm.acknowledge(bad)
        self.command.assert_not_called()
        for result in (subprocess.TimeoutExpired("sensitive", 1), subprocess.CompletedProcess([], 1, b"", b"sensitive")):
            self.command.side_effect = [response({"state": "running"}), response([self.snapshot()]), result]
            with self.assertRaises(workspace.NotSubmitted) as failure:
                vm.bootstrap(OP)
            self.assertNotIn("sensitive", str(failure.exception))
        self.assertNotIn("workspace-invoke", [c.args[0][1] for c in self.command.call_args_list])

    def test_grant_change_after_request_upload_blocks_invoke(self):
        vm = self.guest(response({"state": "prepared"}))

        def drift(command, **kwargs):
            if self.requests and command[1] == "inspect":
                row = self.snapshot()
                row["configuration"]["mounts"][0]["source"] = "/different/file"
                return response([row])
            return self.rpc(command, **kwargs)

        self.command.side_effect = drift
        with self.assertRaises(workspace.NotSubmitted):
            vm.bootstrap(OP)
        self.assertFalse(self.invocations)

    def test_guest_failure_is_a_saved_result_not_an_invitation_to_replay(self):
        error = {"state": "error", "error": "cannot verify workspace snapshot or exclusive runtime ownership"}
        vm = self.guest(response(error))
        self.assertEqual(vm.bootstrap(OP), error)
        self.assertEqual(vm.observe(OP, "bootstrap"), error)
        for invalid in ({"state": "error"}, error | {"error": "sensitive"}, error | {"exit": 1}, error | {"error": False}):
            self.reply = response(invalid)
            with self.assertRaises(workspace.Uncertain) as failure:
                vm.observe(OP, "bootstrap")
            self.assertNotIn("sensitive", str(failure.exception))
        self.assertEqual(len(self.invocations), 1)

    def process_helper(self, *, ready=b"ready\n", result=b'{"state":"prepared"}', code=0, delay=0):
        self.runtime.write_text(f"""#!{sys.executable} -I
import json, os, signal, sys, time
from pathlib import Path
signal.alarm(5)
home = Path.home()
assert 'SECRET' not in os.environ
verb, = sys.argv[1:]
request = json.loads(sys.stdin.buffer.readline())
assert verb == 'workspace-' + request['request']['action']
(home / 'staged').write_text(json.dumps(request))
sys.stderr.write('private-marker')
time.sleep({delay})
sys.stdout.buffer.write({ready!r})
sys.stdout.flush()
if sys.stdin.buffer.read() != b'invoke\\n':
    sys.exit(1)
(home / 'invoked').touch()
sys.stdout.buffer.write({result!r})
sys.exit({code})
""")
        self.runtime.chmod(0o700)
        return Path.home() / "staged", Path.home() / "invoked"

    def test_process_permission_fences_cancelled_staging_and_uncertain_invocation(self):
        vm = self.guest(response({"state": "running", "pid": 90, "start": "10021"}))
        staged, invoked = self.process_helper(ready=b"error\n")
        with self.assertRaises(workspace.NotSubmitted) as failure:
            vm.release(OP, TASK, PROCESS, before_invoke=lambda: self.fail("staging was rejected"))
        self.assertNotIn("private-marker", str(failure.exception))
        self.assertFalse(invoked.exists())
        self.process_helper()

        def cancel():
            self.assertEqual(json.loads(staged.read_bytes())["operation"], OP)
            self.assertFalse(invoked.exists())
            raise SystemExit("private-marker")

        with self.assertRaises(workspace.NotSubmitted) as failure:
            vm.release(OP, TASK, PROCESS, before_invoke=cancel)
        self.assertNotIn("private-marker", str(failure.exception))
        self.assertFalse(invoked.exists())
        for result, code in [(b"private-marker", 1), (b'{"state":"prepared","state":"prepared"}', 0),
                             (b' ' * (4 << 20) + b'{"state":"prepared"}', 0)]:
            self.process_helper(result=result, code=code)
            with self.assertRaises(workspace.Uncertain) as failure:
                vm.prepare(OP, TASK, PROCESS, ["true"], {})
            self.assertNotIn("private-marker", str(failure.exception))
            self.assertTrue(invoked.exists())
            invoked.unlink()

    def test_prepare_forwards_utf8_args_and_carriers_only_in_private_stdin(self):
        vm = self.guest(response({"state": "prepared"}))
        args = ["/bin/bash", "-c", "printf 'private argument'", "", "\u03b1"]
        env = {"SBX_EXEC_" + "b" * 32: "private value\nline"}
        staged, invoked = self.process_helper()
        launch = self.enterContext(patch("subprocess.Popen", wraps=subprocess.Popen))
        self.assertEqual(vm.prepare(OP, TASK, PROCESS, args, env), {"state": "prepared"})
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], [self.runtime, "workspace-prepare"])
        self.assertEqual(launch.call_args.kwargs["env"], {"HOME": str(Path.home())})
        self.command.assert_not_called()
        launch.reset_mock()
        self.assertTrue(invoked.exists())
        self.assertEqual(json.loads(staged.read_bytes()), {
            "sandbox": SANDBOX, "disk": self.disk.identity, "generation": GENERATION, "run": RUN, **LAUNCH,
            "operation": OP, "request": {"generation": "2" * 32, "action": "prepare", "container": TASK,
                                          "process": PROCESS, "args": args, "env": env},
        })
        for task, process, command, values in (
            (PROCESS, PROCESS, args, env), ("A" * 32, PROCESS, args, env), (TASK, "../" + PROCESS, args, env),
            (TASK, PROCESS, [], env), (TASK, PROCESS, [""], env), (TASK, PROCESS, ["a\0"], env),
            (TASK, PROCESS, ["\udcff"], env), (TASK, PROCESS, ["a" * (1 << 20)], env),
            *((TASK, PROCESS, args, bad) for bad in ({"HOME": "/"}, {"SSH_AUTH_SOCK": ""}, {"PATH": ""},
                                                    {"A=B": ""}, {"X": "\0"}, {"X": True}, {"X": "\udcff"})),
        ):
            with self.assertRaises(workspace.NotSubmitted):
                vm.prepare(OP, task, process, command, values)
        self.command.assert_not_called()
        launch.assert_not_called()

    def test_process_staging_has_a_deadline(self):
        vm = self.guest(response({"state": "prepared"}))
        _, invoked = self.process_helper(delay=1)
        with patch.object(workspace, "PROCESS_TIMEOUT", 0.2), self.assertRaises(workspace.NotSubmitted):
            vm.prepare(OP, TASK, PROCESS, ["true"], {})
        self.assertFalse(invoked.exists())

    def test_attach_only_hands_off_interactive_client_for_verified_run_and_process(self):
        vm = self.guest(None)
        with patch("subprocess.Popen") as launch:
            self.assertIs(vm.attach(PROCESS), launch.return_value)
            launch.assert_called_once_with(
                [CONTAINER, "exec", "-it", "--user", "0:0", "--workdir", "/", RUN["id"],
                 "/opt/sbx/sbx-guest", "attach", PROCESS], env={"HOME": str(Path.home())})
            self.assertEqual({c.args[0][1] for c in self.command.call_args_list}, {"workspace-verify", "inspect"})
            launch.return_value.wait.assert_not_called()
            launch.reset_mock()
            with self.assertRaises(SystemExit):
                vm.attach("../" + PROCESS)
            for state in ("stopped", "running"):
                row = self.snapshot(state)
                if state == "running":
                    row["configuration"]["mounts"].pop()
                self.command.side_effect = [response({"state": state}), response([row])]
                with self.assertRaises(SystemExit):
                    vm.attach(PROCESS)
            launch.assert_not_called()

    def test_release_requires_exact_guest_process_stamp(self):
        stamp = {"state": "running", "pid": 90, "start": "10021"}
        vm = self.guest(response(stamp))
        staged, invoked = self.process_helper(result=json.dumps(stamp).encode())
        events = []

        def ready():
            self.assertTrue(staged.exists())
            self.assertFalse(invoked.exists())
            events.append("ready")

        self.assertEqual(vm.release(OP, TASK, PROCESS, before_invoke=ready), stamp)
        self.assertEqual(events, ["ready"])
        self.assertTrue(invoked.exists())
        self.assertEqual(json.loads(staged.read_bytes())["request"], {
            "generation": "2" * 32, "action": "release", "container": TASK, "process": PROCESS,
        })
        for changes in ({"state": "prepared"}, {"pid": True}, {"pid": 90.0}, {"pid": 1}, {"start": 123},
                        {"start": "-1"}, {"start": "1\n"}, {"start": str(1 << 64)}, {"exit": 0}):
            self.reply = response(stamp | changes)
            with self.subTest(changes=changes), self.assertRaises(workspace.Uncertain):
                vm.observe(OP, "release")

    def test_status_reads_primary_exit_without_an_attach_client(self):
        for receipt in ({"state": "prepared"}, {"state": "running"}, {"state": "exited", "exit": 23},
                        {"state": "clean", "exit": 0}):
            vm = self.guest(response(receipt))
            self.assertEqual(vm.status(OP, TASK, PROCESS), receipt)
            self.assertEqual(self.requests, [{"generation": "2" * 32, "action": "status", "container": TASK, "process": PROCESS}])
        for bad in ({"state": "running", "exit": 0}, {"state": "exited"}, {"state": "unknown"},
                    *({"state": "clean", "exit": value} for value in (False, 0.0, "0", -1, 256, None))):
            self.reply = response(bad)
            with self.subTest(bad=bad), self.assertRaises(workspace.Uncertain):
                vm.observe(OP, "status")

    def test_clean_requires_reaped_receipt_not_just_primary_exit(self):
        receipt = {"state": "clean", "exit": 137}
        vm = self.guest(response(receipt))
        self.assertEqual(vm.clean(OP, TASK, PROCESS), receipt)
        self.assertEqual(self.requests, [{"generation": "2" * 32, "action": "clean", "container": TASK, "process": PROCESS}])
        for bad in ({"state": "exited", "exit": 137}, {"state": "clean"}, {"state": "running"}, {"state": "clean", "exit": True}):
            self.reply = response(bad)
            with self.subTest(bad=bad), self.assertRaises(workspace.Uncertain):
                vm.observe(OP, "clean")

    def test_inventory_checks_unique_owned_bindings_and_parent_chain(self):
        slot = {"slot": SLOT, "identity": IMAGE["identity"], "parent": PARENT}
        unit = UNIT | {"processes": [PROCESS]}
        listing = {"state": "ready", "containers": [unit], "slots": [slot]}
        vm = self.guest(response(listing))
        self.assertEqual(vm.inventory(OP), listing)
        self.assertEqual([call.args[0] for call in self.command.call_args_list], [[self.runtime, "workspace-inventory"]])
        for containers, slots in (([], []), ([], [slot]), ([unit | {"processes": []}], [slot])):
            expected = listing | {"containers": containers, "slots": slots}
            self.reply = response(expected)
            self.assertEqual(vm.inventory(OP), expected)
        for changes in (
            {"containers": None}, {"slots": []}, {"slots": [slot, slot]}, {"slots": [slot | {"slot": []}]},
            {"slots": [slot | {"identity": IMAGE["identity"] | {"layers": []}}]},
            {"slots": [slot | {"identity": IMAGE["identity"] | {"command": ["/workspace/tool"]}}]},
            {"containers": [unit, unit | {"container": "1" * 32, "pid": 43, "processes": []}]},
            {"containers": [unit | {"processes": [PROCESS, PROCESS]}]}, {"containers": [unit | {"pid": False}]},
            {"containers": [unit | {"processes": ["not an id"]}]}, {"containers": [unit | {"parent": "bad"}]},
            {"containers": [unit | {"parent": GENERATION["identity"]["index"]}],
             "slots": [slot | {"parent": GENERATION["identity"]["index"]}]},
        ):
            self.reply = response(listing | changes)
            with self.subTest(changes=changes), self.assertRaises(workspace.Uncertain):
                vm.inventory(OP)

    def test_retire_targets_exact_task_and_requires_retired_reply(self):
        vm = self.guest(response({"state": "retired"}))
        self.assertEqual(vm.retire(OP, TASK), {"state": "retired"})
        self.assertEqual(self.requests, [{"generation": "2" * 32, "action": "retire", "container": TASK}])
        self.reply = response({"state": "stopped"})
        with self.assertRaises(workspace.Uncertain):
            vm.observe(OP, "retire")
        with self.assertRaises(workspace.NotSubmitted):
            vm.retire(OP, "bad")
        self.assertEqual(len(self.invocations), 1)

    def test_shutdown_requires_explicit_guest_stop_not_an_empty_inventory(self):
        vm = self.guest(response({"state": "stopped"}))
        self.assertEqual(vm.shutdown(OP), {"state": "stopped"})
        self.assertEqual(self.requests, [{"generation": "2" * 32, "action": "shutdown"}])
        self.reply = response({"state": "ready", "containers": [], "slots": []})
        with self.assertRaises(workspace.Uncertain):
            vm.observe(OP, "shutdown")

    def test_ensure_rejects_reopening_and_binds_saved_reply_to_request(self):
        started = UNIT | {"state": "running"}
        vm = self.guest(response(started))
        previous = {"/mnt/prior": "directory", FILE.destination: "file"}
        for history in (previous, {}):
            with self.subTest(history=history), self.assertRaises(workspace.NotSubmitted):
                vm.ensure(OP, TASK, SLOT, IMAGE, mounts=(FILE,), ssh=False, create=False, previous=history)
        self.assertFalse(self.command.called)
        expected = {"slot": SLOT, "container": TASK, "identity": IMAGE["identity"]}
        self.assertEqual(vm.observe(OP, "ensure", **expected), started)
        for changes in ({"slot": PROCESS}, {"container": PROCESS}, {"parent": GENERATION["identity"]["manifest"]},
                        {"pid": False}, {"start": 4}, {"state": "ready"}, {"extra": []}):
            self.reply = response(started | changes)
            with self.subTest(changes=changes), self.assertRaises(workspace.Uncertain):
                vm.observe(OP, "ensure", **expected)
        self.assertFalse(self.invocations)

    def test_prepared_ensure_uses_the_pinned_identity_without_export_or_upload(self):
        started = UNIT | {"state": "running"}
        vm = self.guest(response(started))
        result = vm.ensure(OP, TASK, SLOT, IMAGE, mounts=(FILE,), ssh=True, create=True, previous={}, prepared=True)
        self.assertEqual(result, started)
        self.assertEqual(self.requests, [{
            "action": "ensure", "generation": RUN["id"][6:], "container": TASK, "slot": SLOT,
            "identity": IMAGE["identity"], "create": True, "prepared": True, "previous": {}, "ssh": True,
            "mounts": [{"destination": FILE.destination, "kind": "file", "writable": FILE.is_writable}],
        }])
        self.assertFalse(any(c.args[0][1] == "image" or f"/opt/sbx/{OP}.tar" in c.args[0]
                             for c in self.command.call_args_list))

    def test_ensure_rejects_invalid_image_grants_or_target_history_before_transfer(self):
        vm = self.guest(response(UNIT | {"state": "running"}))
        arguments = {"container": TASK, "slot": SLOT, "generation": IMAGE, "mounts": (FILE,),
                     "ssh": False, "create": True, "previous": {}}
        for changes in (
            {"slot": "../" + SLOT}, {"generation": IMAGE | {"stage": "sbx/tool:latest"}},
            {"generation": IMAGE | {"identity": IMAGE["identity"] | {"manifest": False}}},
            {"generation": IMAGE | {"credentials": "sensitive"}}, {"generation": None},
            {"ssh": True}, {"ssh": 0}, {"create": 1}, {"mounts": (FILE, FILE)}, {"prepared": 1},
            {"prepared": True, "generation": IMAGE | {"stage": "sbx/tool:latest"}},
            {"mounts": (replace(FILE, source="/other"),)}, {"mounts": (replace(FILE, writable=True),)},
            {"previous": None}, {"previous": {"/run/sbx-data": "directory"}}, {"previous": {"/mnt/../root": "file"}},
            {"previous": {FILE.destination: "transcripts"}}, {"create": True, "previous": {FILE.destination: "file"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(workspace.NotSubmitted):
                subject = replace(vm, instance=replace(ANCHOR, forward_agent=False)) if changes.get("ssh") else vm
                subject.ensure(OP, **(arguments | changes))
        self.assertFalse(self.command.called)

    def test_create_exports_pinned_local_arm64_image_to_private_staging_and_rechecks_before_upload(self):
        self.assert_private_export(0o600)

    def test_service_created_image_is_private_before_upload(self):
        self.assert_private_export(0o644)

    def assert_private_export(self, mode):
        vm = self.guest(response(UNIT | {"state": "running"}))
        generation = IMAGE | {"stage": "sbx/sbx-trust:" + "a" * 64 + "-" + "b" * 32}
        stage = generation["stage"]
        saved = []
        transfers = []
        archive = b"opaque OCI bytes\x00\xff"

        def export(command, **kwargs):
            if command[1:3] == ["image", "inspect"]:
                self.assertEqual(command[3:], [stage])
                return response([image(stage)])
            if command[1:3] == ["image", "save"]:
                self.assertEqual(command[3:6], ["--platform", "linux/arm64", "--output"])
                path = Path(command[6])
                self.assertTrue(path.is_absolute())
                self.assertEqual(path.parent.parent, Path.home() / ".sbx/state/operations")
                self.assertFalse(path.exists())
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(kwargs["env"]["TMPDIR"], str(path.parent))
                self.assertEqual(kwargs["umask"], 0o077)
                self.assertEqual(command[7:], [stage])
                self.assertGreater(kwargs["timeout"], 0)
                path.write_bytes(archive)
                path.chmod(mode)
                saved.append(path)
                return response({})
            if command[1] == "exec" and f"/opt/sbx/{OP}.tar" in command:
                self.assertEqual(command[2:8], ["-i", "--user", "0:0", "--workdir", "/", ANCHOR.name])
                self.assertGreater(kwargs["timeout"], 0)
                self.assertEqual(os.fstat(kwargs["stdin"].fileno()).st_mode, stat.S_IFREG | 0o600)
                transfers.append(kwargs["stdin"].read())
                self.assertFalse(self.invocations)
                return response({})
            return self.rpc(command, **kwargs)

        self.command.side_effect = export
        vm.ensure(OP, TASK, SLOT, generation, mounts=(HISTORY,), ssh=True, create=True, previous={})
        self.assertEqual(transfers, [archive])
        self.assertFalse(saved[0].parent.exists())
        actions = [c.args[0][1] for c in self.command.call_args_list]
        self.assertIn("workspace-verify", actions[actions.index("image"):actions.index("exec")])
        self.assertEqual(self.requests, [{"generation": "2" * 32, "action": "ensure", "container": TASK, "slot": SLOT,
                                         "identity": IMAGE["identity"], "mounts": [{"destination": HISTORY.destination,
                                         "kind": "directory", "writable": True}], "ssh": True, "create": True, "previous": {}}])

    def test_export_rejects_an_aliased_operation_directory_before_save(self):
        operations = Path.home() / ".sbx/state/operations"
        target = Path.home() / "outside"
        target.mkdir(mode=0o700)
        operations.symlink_to(target)
        vm = self.guest(response(UNIT | {"state": "running"}))

        def export(command, **kwargs):
            self.assertNotEqual(command[1:3], ["image", "save"])
            return self.rpc(command, **kwargs)

        self.command.side_effect = export
        with self.assertRaises(workspace.NotSubmitted):
            vm.ensure(OP, TASK, SLOT, IMAGE, mounts=(), ssh=False, create=True, previous={})
        self.assertEqual(list(target.iterdir()), [])

    def test_failed_unsafe_or_retagged_export_never_reaches_anchor(self):
        source = Path.home() / "source.tar"
        source.write_bytes(b"unrelated")
        source.chmod(0o644)
        saved = []

        def export(command, **kwargs):
            if command[1:3] == ["image", "inspect"]:
                return response([image(IMAGE["stage"], 2 if scenario == "retag" else 1)])
            if command[1:3] == ["image", "save"]:
                path = Path(command[6])
                saved.append(path)
                if scenario == "link":
                    path.symlink_to(source)
                elif scenario == "hardlink":
                    path.hardlink_to(source)
                elif scenario in ("replaced", "exposed"):
                    if scenario == "replaced":
                        path.parent.rename(path.parent.with_name("original"))
                        path.parent.mkdir(mode=0o700)
                    else:
                        path.parent.chmod(0o755)
                    path.write_bytes(b"unrelated")
                    path.chmod(0o644)
                else:
                    path.touch(mode=0o600)
                    path.write_bytes(b"partial")
                    if scenario == "writable":
                        path.chmod(0o664)
                if scenario == "failed":
                    return subprocess.CompletedProcess([], 1, b"", b"sensitive")
                return response({})
            if command[1] == "exec" and f"/opt/sbx/{OP}.tar" in command:
                self.fail("transferred an unchecked image")
            return self.rpc(command, **kwargs)

        for scenario in ("retag", "failed", "link", "hardlink", "writable", "replaced", "exposed"):
            vm = self.guest(response(UNIT | {"state": "running"}))
            self.command.side_effect = export
            with self.subTest(scenario=scenario):
                with self.assertRaises(workspace.NotSubmitted) as failure:
                    vm.ensure(OP, TASK, SLOT, IMAGE, mounts=(), ssh=False, create=True, previous={})
                self.assertNotIn("sensitive", str(failure.exception))
                self.assertFalse(self.invocations)
                if scenario == "replaced":
                    replacement = saved.pop()
                    self.assertTrue(replacement.exists())
                    self.assertEqual(stat.S_IMODE(replacement.stat().st_mode), 0o644)
                    self.assertEqual(replacement.read_bytes(), b"unrelated")
                self.assertFalse(any(path.parent.exists() for path in saved))
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)
                self.assertEqual(source.read_bytes(), b"unrelated")

    def assert_guarded(self):
        commands = [c.args[0][1] for c in self.command.call_args_list[:-1]]
        checks = []
        for command in reversed(commands):
            if command not in ("workspace-verify", "inspect"):
                break
            checks.append(command)
        self.assertEqual(set(checks), {"workspace-verify", "inspect"})

    def running(self, command, **kwargs):
        return self.inspect_state(command, "running")

    def inspect_state(self, command, state):
        if command[1] == "workspace-verify":
            return response({"state": state})
        if command[1] == "inspect":
            if state == "absent":
                return subprocess.CompletedProcess([], 1, b"", f"Error: container not found: {ANCHOR.name}\n".encode())
            return response([self.snapshot(state)])
        self.fail(f"unexpected command: {command[1]}")

    def helpers(self):
        libexec = self.runtime.parent / "libexec"
        libexec.mkdir(mode=0o755)
        (libexec / "sbx-runtime").touch(mode=0o755)
        self.runtime.symlink_to(libexec / "sbx-runtime")
        tools = ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc")
        for name in tools:
            (libexec / name).write_bytes(name.encode() + b"\x00\xff")
            (libexec / name).chmod(0o755)
        return libexec, tools

    def test_unsafe_helper_fails_before_mutating_the_anchor(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        libexec, _ = self.helpers()
        helper = libexec / "runc"
        self.command.side_effect = lambda cmd, **kw: response({}) if cmd[1] == "exec" else self.running(cmd, **kw)
        with simulate_owner(helper, os.geteuid() + 1), self.assertRaises(SystemExit):
            vm.install()
        helper.chmod(0o777)
        with self.assertRaises(SystemExit):
            vm.install()
        helper.unlink()
        helper.symlink_to(libexec / "containerd")
        with self.assertRaises(SystemExit):
            vm.install()
        self.assertNotIn("exec", [c.args[0][1] for c in self.command.call_args_list])

    def test_install_streams_private_tools_beside_resolved_runtime_only_to_verified_anchor(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        libexec, tools = self.helpers()
        received = {}

        def install(command, **kwargs):
            if command[1] != "exec":
                return self.running(command, **kwargs)
            self.assertEqual(command[:9], [CONTAINER, "exec", "-i", "--user", "0:0", "--workdir", "/", RUN["id"], "/usr/bin/env"])
            self.assertEqual(command[9:12], ["-i", "PATH=/usr/bin:/bin", "/bin/sh"])
            self.assertGreater(kwargs["timeout"], 0)
            self.assertNotIn("SECRET", kwargs["env"])
            self.assert_guarded()
            # This boundary checks the requested permissions, not their effect on a Linux filesystem.
            if "mkdir" in command[13]:
                self.assertFalse(received)
                self.assertIn("/opt/sbx", command[13])
                self.assertIn("700", command[13])
                self.assertNotIn("mkdir -p", command[13])
            else:
                path, = [arg for arg in command if str(arg).startswith("/opt/sbx/")]
                received[path] = kwargs["stdin"].read()
                self.assertIn("755", " ".join(command[13:]))
            return response({})

        self.command.side_effect = install
        with simulate_owner(libexec / "runc", 0):
            vm.install()
        self.assertEqual(received, {"/opt/sbx/" + name: (libexec / name).read_bytes() for name in tools})

        def stop_after_setup(command, **kwargs):
            if command[1] == "exec":
                self.assertIn("mkdir", command[13], "unexpected upload to stopped VM")
                return response({})
            stopped = any(c.args[0][1] == "exec" for c in self.command.call_args_list)
            return self.inspect_state(command, "stopped" if stopped else "running")

        self.command.reset_mock()
        self.command.side_effect = stop_after_setup
        with self.assertRaises(SystemExit):
            vm.install()

    def test_transitions_fence_each_side_and_forward_only_selected_agent_at_start(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        for action, before, after in (("start", "stopped", "running"), ("stop", "running", "stopped"),
                                      ("delete", "stopped", "absent")):
            self.command.reset_mock()
            socket = "/private/test.sock" if action == "start" else None

            def transition(command, **kwargs):
                if command[1] != action:
                    changed = any(c.args[0][1] == action for c in self.command.call_args_list)
                    return self.inspect_state(command, after if changed else before)
                self.assert_guarded()
                self.assertEqual(command, [CONTAINER, action, RUN["id"]])
                self.assertGreater(kwargs["timeout"], 0)
                self.assertEqual(kwargs["env"].get("SSH_AUTH_SOCK"), socket)
                self.assertNotIn("SECRET", kwargs["env"])
                return response({})

            self.command.side_effect = transition
            vm.transition(action, agent_socket=socket)
            actions = [c.args[0][1] for c in self.command.call_args_list]
            self.assertEqual(actions.count(action), 1)
            self.assertEqual(set(actions[actions.index(action) + 1:]), {"workspace-verify", "inspect"})
            self.command.reset_mock()
            with self.assertRaises(SystemExit):
                vm.transition("delete" if before == "running" else "stop")
            self.assertTrue(all(c.args[0][1] in ("workspace-verify", "inspect") for c in self.command.call_args_list))
        self.command.reset_mock()
        with self.assertRaises(SystemExit):
            vm.transition("start")
        self.command.assert_not_called()
        self.command.side_effect = lambda cmd, **kw: response({}) if cmd[1] == "stop" else self.running(cmd, **kw)
        with self.assertRaises(SystemExit):
            vm.transition("stop")

    def test_create_passes_native_grants_then_requires_stopped_confirmation(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        stopped = response({"state": "stopped"})
        def create_vm(command, **kwargs):
            return stopped if command[1] == "workspace-create" else self.inspect_state(command, "stopped")

        self.command.side_effect = create_vm
        vm.create()
        create, = [c for c in self.command.call_args_list if c.args[0][1] == "workspace-create"]
        self.assertEqual(create.args[0], [self.runtime, "workspace-create"])
        self.assertEqual(json.loads(create.kwargs["input"]), {
            "sandbox": SANDBOX, "disk": self.disk.identity, "generation": GENERATION, "run": RUN,
            "workspace": WORKSPACE["source"], "ssh": True,
            "mounts": [{"source": HISTORY.source, "destination": HISTORY.destination, "kind": "transcripts", "writable": True},
                       {"source": FILE.source, "destination": FILE.destination, "kind": "file", "writable": False}],
        })
        actions = [c.args[0][1] for c in self.command.call_args_list]
        self.assertEqual(set(actions[actions.index("workspace-create") + 1:]), {"workspace-verify", "inspect"})
        self.command.side_effect = lambda cmd, **kw: stopped if cmd[1] == "workspace-create" else self.running(cmd, **kw)
        with self.assertRaises(SystemExit):
            vm.create()

    def test_inspect_rejects_anchor_drift_despite_running_native_reply(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        for path, value in (
            (("initProcess", "environment"), ["PATH=/usr/bin", "HOME=/home/sandbox", "LD_PRELOAD=/workspace/lib"]),
            (("stopSignal",), "SIGQUIT"), (("platform", "variant"), "v7"), (("readOnly",), 0), (("ssh",), 1),
            (("labels", "sbx.project"), "f" * 64), (("image", "descriptor", "digest"), "sha256:" + "f" * 64),
            (("networks",), [{}]), (("dns", "nameservers"), []), (("capAdd",), []), (("readonlyPaths",), []),
            (("mounts", 0, "source"), "/other"), (("mounts", 0, "options"), []), (("mounts", 1, "destination"), "/"),
            (("mounts", -1, "options"), ["ro"]), (("mounts", -1, "source"), str(self.path.resolve()).upper()),
            (("mounts", -1, "type", "block", "sync"), {"fsync": False}), (("mounts", -1, "type", "block", "cache"), {}),
            (("mounts", -1, "type", "block", "extra"), 0), (("mounts", -1, "destination"), "/run/SBX-data"),
        ):
            row = self.snapshot()
            obj = row["configuration"]
            for key in path[:-1]:
                obj = obj[key]
            obj[path[-1]] = value
            self.command.side_effect = [response({"state": "running"}), response([row])]
            with self.subTest(path=path), self.assertRaises(SystemExit):
                vm.inspect()

    def test_inspect_requires_native_and_apple_agreement_on_exact_owner(self):
        vm = workspace.Workspace(CONTAINER, self.disk, ANCHOR)
        absent = subprocess.CompletedProcess([], 1, b"", f"Error: container not found: {ANCHOR.name}\n".encode())
        for state in ("running", "stopped", "absent"):
            self.command.reset_mock()
            self.command.side_effect = [response({"state": state}), absent if state == "absent" else response([self.snapshot(state)])]
            self.assertEqual(vm.inspect(), None if state == "absent" else state)
            verify, inspect = self.command.call_args_list
            self.assertEqual(verify.args[0], [self.runtime, "workspace-verify"])
            self.assertEqual(json.loads(verify.kwargs["input"]), {
                "sandbox": SANDBOX, "disk": self.disk.identity, "generation": GENERATION, "run": RUN, **LAUNCH,
            })
            self.assertEqual(inspect.args[0], [CONTAINER, "inspect", RUN["id"]])
            self.assertGreater(inspect.kwargs["timeout"], 0)
        self.command.side_effect = [response({"state": "stopped"}), response([self.snapshot()])]
        with self.assertRaises(SystemExit):
            vm.inspect()
        self.command.reset_mock()
        for changes in ({"token": "X" * 64}, {"project": None}, {"name": SANDBOX},
                        {"generation": GENERATION | {"stage": "sbx/user:" + "a" * 32}}):
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                replace(vm, instance=replace(ANCHOR, **changes)).inspect()
        self.command.assert_not_called()
