"""Offline checks for the opt-in VM runner's mutation boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import integration_network as network
from image_fixture import image
from sbx.cache import prepare_bundle
from sbx.image.generations import image_identity, record_current
from sbx.runtime.workspace import Workspace, _UPLOAD
from sbx.workspace import persistent
from sbx.state import state_lock
from workspace_runtime import Container, archive, install_guest_tools
from test_startup import CONTAINER


class IntegrationGuardTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.tools = root / "bin"
        self.source = root / "helpers"
        self.runner = network.NetworkIntegrationTests()
        self.runner.home = root / "home"
        self.runner.workspace = root / "workspace"
        self.runner.state = self.runner.home / ".sbx/state"
        self.runner.before = set()
        self.stage = "sbx/ubuntu:" + "a" * 32
        self.runner.generation = {"stage": self.stage, "identity": image_identity(image(self.stage), self.stage, "ubuntu")}
        self.runner.container = self.source / "container"
        for directory in (self.tools, self.source, self.runner.home, self.runner.workspace, self.runner.state):
            directory.mkdir(mode=0o700, parents=True)
        self.enterContext(patch.dict(os.environ, clear=True, HOME=str(self.runner.home), PATH=str(self.tools)))
        for tool in ("container", "sbx-network", "sbx-network-guest", "sbx-runtime"):
            path = self.source / tool
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o700)
        (self.tools / "sbx-runtime").symlink_to(self.source / "sbx-runtime")
        install_guest_tools(self.source)

    def prepare(self):
        self.runner.prepare_tools(self.tools, self.source / "sbx-network")

    def test_unowned_mutations_never_reach_either_executable(self):
        entry = self.runner.home / "entry"
        for name in ("container", "sbx-runtime"):
            (self.source / name).write_text('#!/bin/sh\n: > "$HOME/entry"\nprintf reached\n')
        self.prepare()
        other = "sbx-r-" + "b" * 32
        attempts = [("start", other), ("stop", other), ("delete", other), ("delete", "--force", other),
                    ("create", "--name", other), ("exec", "-i", "--user", "0:0", "--workdir", "/", other, "true"),
                    ("exec", other, "true"), ("system", "start"), ("image", "delete", self.stage),
                    ("image", "tag", self.stage, "sbx/ubuntu:latest"), ("build", "."), ("system", "kernel", "set")]
        for args in attempts:
            with self.subTest(args=args):
                result = network.run("container", *args, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("reached", result.stdout)
                self.assertFalse(entry.exists())
        for action in ("workspace-provision", "workspace-create", "workspace-invoke", "workspace-inventory",
                       "workspace-prepare", "workspace-release", "workspace-observe", "workspace-ack", "other"):
            with self.subTest(action=action):
                result = network.run("sbx-runtime", action, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("reached", result.stdout)
                self.assertFalse(entry.exists())

    def prepare_boundary(self):
        fixture = Container()
        fixture.set_image_layers(archive([]), archive([]))
        row = image(self.stage)
        row["variants"][0]["digest"] = fixture.manifest
        self.runner.generation["identity"] = image_identity(row, self.stage, "ubuntu")
        (self.runner.home / ("tag-" + self.stage.replace("/", "-"))).write_text(json.dumps(row))
        header = f"#!{sys.executable} -I\ntests = {str(Path(__file__).parent)!r}\n"
        self.runner.container.write_text(header + '''
import sys
from pathlib import Path
if sys.argv[1] in ("start", "exec", "stop", "delete"):
    with (Path.home() / "container-mutations").open("a") as entries:
        print(sys.argv[1], file=entries)
''' + CONTAINER)
        (self.source / "sbx-runtime").write_text(header + '''
import sys
from pathlib import Path
with (Path.home() / "runtime-entries").open("a") as entries:
    print(sys.argv[1], file=entries)
''' + CONTAINER)
        self.prepare()
        self.entries = self.runner.home / "runtime-entries"
        self.entries.touch()
        return row

    def test_seed_guard_fences_existing_ids_foreign_disks_placeholders_and_non_seed_actions(self):
        old_vm = "sbx-r-" + "1" * 32
        old_seed = "sbx-s-" + "2" * 32
        self.runner.before.update((old_vm, old_seed))
        self.prepare_boundary()
        staging = self.runner.home / ".sbx/cache/staging"
        staging.parent.mkdir(mode=0o700)
        staging.mkdir(mode=0o700)
        seed = "sbx-s-" + "3" * 32
        (staging / old_seed).mkdir(mode=0o700)
        directory = staging / seed
        directory.mkdir(mode=0o700)
        request = {"sandbox": seed, "generation": self.runner.generation}

        def invoke(action, fields, *, allowed=False):
            before = self.entries.read_text().splitlines()
            result = subprocess.run(["sbx-runtime", action], input=json.dumps(fields),
                                    text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode == 0, allowed, result.stderr)
            self.assertEqual(self.entries.read_text().splitlines(), before + ([action] if allowed else []))
            if allowed:
                return json.loads(result.stdout)

        def placeholder():
            path = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="sbx-seed-", dir="/tmp"))).resolve()
            (path / ".sbx").mkdir(mode=0o700)
            return path

        old_path = placeholder()
        for bad in ({"sandbox": old_seed}, {"generation": {}}, {"source": {}}, {"sandbox": "sbx-s-../x"}):
            invoke("workspace-provision", request | bad)
        foreign = directory / "disk.ext4"
        foreign.touch(mode=0o600)
        invoke("workspace-provision", request)
        foreign.unlink()
        staging.chmod(0o755)
        invoke("workspace-provision", request)
        staging.chmod(0o700)
        disk = invoke("workspace-provision", request, allowed=True)
        invoke("workspace-provision", request)
        with self.assertRaises(AssertionError):
            self.runner.verify_seeds()
        path = placeholder()
        name = "sbx-r-" + "4" * 32
        owner = {"id": name, "token": "5" * 64, "project": "6" * 64}
        create = request | {"disk": disk, "workspace": str(path), "mounts": [], "ssh": False, "run": owner}
        invoke("workspace-create", create)
        marker = directory / "seed.json"
        marker.write_text(json.dumps({"sandbox": seed, "disk": disk}))
        marker.chmod(0o400)
        for bad in ({"workspace": str(self.runner.workspace)}, {"workspace": str(old_path)}, {"mounts": [{}]},
                    {"ssh": True}, {"ssh": 0}, {"disk": disk | {"inode": 0}}, {"run": owner | {"id": old_vm}}):
            invoke("workspace-create", create | bad)
        (path / ".sbx/config.yaml").touch()
        invoke("workspace-create", create)
        (path / ".sbx/config.yaml").unlink()
        invoke("workspace-create", create, allowed=True)
        moved = (path / ".sbx").rename(self.runner.home / "saved")
        (path / ".sbx").mkdir(mode=0o700)
        self.assertNotEqual(network.run("container", "start", name, check=False).returncode, 0)
        (path / ".sbx").rmdir()
        moved.rename(path / ".sbx")
        network.run("container", "start", name)
        for action in ("workspace-prepare", "workspace-release", "workspace-ack", "workspace-invoke"):
            invoke(action, create | {"operation": "7" * 32})
        for args in (("exec", name, "true"), ("exec", "-i", "--user", "0:0", "--workdir", "/", name, "true")):
            self.assertNotEqual(network.run("container", *args, check=False).returncode, 0)
        for fields in ({"action": "bootstrap", "seed": False, "mounts": [], "ssh": False},
                       {"action": "bootstrap", "seed": 1, "mounts": [], "ssh": False},
                       {"action": "prepare-image", "identity": {}}, {"action": "ensure"}, {"action": "release"}):
            payload = json.dumps(fields | {"generation": name[6:]}).encode()
            command = ["container", "exec", "-i", "--user", "0:0", "--workdir", "/", name, "/usr/bin/env", "-i",
                       "PATH=/usr/bin:/bin", "/bin/sh", "-ceu", _UPLOAD, "sh", "/opt/sbx/" + "8" * 32 + ".json",
                       str(len(payload))]
            self.assertNotEqual(subprocess.run(command, input=payload, capture_output=True, timeout=10).returncode, 0)
        network.run("container", "stop", name)
        network.run("container", "delete", name)
        mutations = (self.runner.home / "container-mutations").read_text().splitlines()
        self.assertEqual(mutations, ["start", "stop", "delete"])

    def test_only_the_reserved_disk_and_recorded_run_can_reach_native_mutations(self):
        row = self.prepare_boundary()
        pin = self.runner.generation
        with state_lock("images") as state:
            record_current(state, "ubuntu", pin, "0" * 64)
            bundle = prepare_bundle(self.tools / "container", state, "ubuntu", pin, pin, None)
        path = self.runner.home / ".sbx/cache/prepared/builtin" / bundle.generation / "disk.ext4"
        source = {"bundle": "builtin/" + bundle.generation,
                  "disk": {"device": path.stat().st_dev, "inode": path.stat().st_ino}}
        self.runner.verify_seeds()
        other = {"id": "other", "configuration": {"mounts": [{"source": str(path)}]}}
        with patch.object(self.runner, "inventory", return_value=[other]), self.assertRaises(AssertionError):
            self.runner.verify_seeds()
        key, project = persistent.project_identity(self.runner.workspace)
        info = self.runner.workspace.stat()
        name = "sbx-p-" + "b" * 32
        instance = {"id": name, "token": "c" * 32, "generation": self.runner.generation, "project": project,
                    "device": info.st_dev, "inode": info.st_ino}
        slot = {"image": "ubuntu", "generation": self.runner.generation, "use_config": True,
                "trust": None, "mode": "shared"}
        record = {"instance": instance, "slots": {"d" * 32: slot}, "tasks": {}, "processes": {},
                  "run_id": None}
        entries = self.entries

        def invoke(action, request):
            return subprocess.run(["sbx-runtime", action], input=json.dumps(request) + "\n",
                                  text=True, capture_output=True, timeout=10)

        def check_ownership(action, request, mismatches):
            before = entries.read_text().splitlines()
            for fields in mismatches:
                with self.subTest(action=action, fields=fields):
                    rejected = invoke(action, request | fields)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertNotIn("Traceback", rejected.stderr)
                    self.assertEqual(entries.read_text().splitlines(), before)
            accepted = invoke(action, request)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(entries.read_text().splitlines(), [*before, action])
            return json.loads(accepted.stdout)

        with state_lock(key) as state:
            persistent.reserve_id(state, key, instance)
            persistent.begin(state, key, record, "provision")
            request = {"sandbox": name, "generation": self.runner.generation}
            foreign = {"sandbox": "sbx-p-" + "f" * 32}
            destination = self.runner.home / ".sbx/runtime" / name
            destination.parent.mkdir(mode=0o700)
            destination.mkdir(mode=0o700)
            existing = destination / "disk.ext4"
            existing.write_bytes(b"unowned")
            before = entries.read_text()
            self.assertNotEqual(invoke("workspace-provision", request | {"source": source}).returncode, 0)
            self.assertEqual(entries.read_text(), before)
            self.assertEqual(existing.read_bytes(), b"unowned")
            existing.unlink()
            destination.rmdir()
            self.assertNotEqual(invoke("workspace-provision", request).returncode, 0)
            self.assertEqual(entries.read_text(), before)
            disk = check_ownership("workspace-provision", request | {"source": source}, [
                foreign, {"source": source | {"bundle": "builtin/" + "0" * 64}},
                {"source": source | {"disk": source["disk"] | {"inode": 0}}},
            ])
            self.assertNotEqual(disk, source["disk"])
            record.update(disk=disk, run_id="sbx-r-" + "e" * 32, shares={}, network={}, share_approvals={},
                          use_config=True, phase="starting", tools=["bash"], images=[pin["identity"]])
            persistent.begin(state, key, record, "create")
            vm = persistent.make_instance(record)
            run = {"id": vm.name, "token": vm.token, "project": vm.project}
            request.update(disk=disk, run=run)
            mismatches = [foreign, {"run": {**run, "id": "sbx-r-" + "f" * 32}}, {"run": {**run, "project": "0" * 64}},
                          {"run": {**run, "token": "0" * 64}}, {"disk": {**disk, "inode": disk["inode"] + 1}}]
            create = {**request, "workspace": str(self.runner.workspace), "mounts": [], "ssh": False}
            check_ownership("workspace-create", create, [*mismatches, {"workspace": str(self.runner.home)}])

            persistent.begin(state, key, record, "start")
            network.run("container", "start", vm.name)
            operation = persistent.begin(state, key, record, "bootstrap")
            (self.runner.home / ("network-" + vm.name)).touch()
            packet = {"action": "bootstrap", "generation": vm.name.removeprefix("sbx-r-"), "mounts": [], "ssh": False}
            (self.runner.home / (operation + ".json")).write_text(json.dumps(packet))
            packet = {**create, "operation": operation}
            mismatches += [{"workspace": str(self.runner.home)}, {"ssh": True}]
            result = check_ownership("workspace-invoke", packet, mismatches)
            self.assertEqual(result, {"state": "completed"})
            self.assertEqual(check_ownership("workspace-observe", packet, mismatches), {"state": "ready"})
            record.update(intent=None, phase="ready")
            persistent.save_project(state, key, record)
            self.assertEqual(check_ownership("workspace-ack", packet, mismatches), {"state": "acknowledged"})
            inventory = {**create, "operation": "5" * 32}
            self.assertEqual(check_ownership("workspace-inventory", inventory, mismatches),
                             {"state": "ready", "containers": [], "slots": []})
            cold = {"sandbox": name, "generation": self.runner.generation, "workload": self.runner.generation}
            self.assertEqual(check_ownership("workspace-images", cold, [{"workload": {}}]),
                             {"images": {self.stage: row}})

            task, process = "1" * 32, "2" * 32
            slot["parent"] = persistent._parent(self.runner.generation["identity"])
            record["tasks"][task] = {"slot": "d" * 32, "parent": slot["parent"], "pid": 10, "start": "11", "shares": {}}
            proof = {"token": "a" * 64, "device": 1, "inode": 2, "terminal": ""}
            record["processes"][process] = {"container": task, "proof": proof, "created": 1, "command": "bash"}
            command = ["/bin/bash", "-c", "true"]
            guest = self.runner.home / ("guest-" + name)
            guest.write_text(json.dumps({"tasks": {task: {"processes": []}}, "processes": {}, "slots": {}}))
            workspace = Workspace(self.tools / "container", persistent.get_disk(record), vm)
            for action in ("prepare", "release"):
                with self.subTest(action=action):
                    op = persistent.begin(state, key, record, action, container=task, process=process)
                    body = {"action": action, "generation": vm.name[6:], "container": task, "process": process}
                    if action == "prepare":
                        body.update(args=command, env={})
                    before = entries.read_text()
                    for bad in [*mismatches, {"operation": "f" * 32}, {"request": body | {"process": "3" * 32}}]:
                        rejected = invoke("workspace-" + action, {**create, "operation": op, "request": body, **bad})
                        self.assertNotEqual(rejected.returncode, 0)
                        self.assertNotIn("Traceback", rejected.stderr)
                        self.assertEqual(entries.read_text(), before)
                    if action == "prepare":
                        self.assertEqual(workspace.prepare(op, task, process, command, {}), {"state": "prepared"})
                    else:
                        def ready():
                            self.assertTrue((self.runner.home / (op + ".json")).exists())
                            self.assertFalse((self.runner.home / (op + ".reply")).exists())

                        result = workspace.release(op, task, process, before_invoke=ready)
                        self.assertEqual(result, {"state": "running", "pid": 456, "start": "67"})
                    self.assertEqual(entries.read_text().splitlines(), [*before.splitlines(), "workspace-" + action])

            isolated, peer = "6" * 32, "7" * 32
            record["slots"][isolated] = slot | {"mode": "isolated"}
            del record["slots"][isolated]["parent"]
            record["intent"] = None
            managed = persistent.Run(self.tools / "container", state, key, record)
            managed.save()
            managed.mutate("ensure", lambda op: managed.vm.ensure(
                op, peer, isolated, pin, mounts=(), ssh=False, create=True, previous={}, prepared=True,
            ), slot=isolated, container=peer, shares={})
            self.assertEqual(record["tasks"][peer]["slot"], isolated)
            managed.mutate("retire", lambda op: managed.vm.retire(op, peer), container=peer)
            self.assertEqual(set(record["tasks"]), {task})
            record.update(slots={}, tasks={}, processes={}, phase="draining")
            persistent.begin(state, key, record, "shutdown")
            self.assertEqual(check_ownership("workspace-inventory", inventory, mismatches)["slots"], [])
            persistent.begin(state, key, record, "stop")
            network.run("container", "stop", vm.name)
            persistent.begin(state, key, record, "delete")
            network.run("container", "delete", vm.name)

            previous = {"sandbox": name, "generation": self.runner.generation, "source": source}
            self.assertNotEqual(invoke("workspace-provision", previous).returncode, 0)
            existing.unlink()
            destination.rmdir()
            instance["id"] = foreign["sandbox"]
            persistent.reserve_id(state, key, instance)
            record.update(run_id=None, slots={"d" * 32: slot})
            for field in persistent.RUN_FIELDS:
                record.pop(field, None)
            record.pop("disk")
            persistent.begin(state, key, record, "provision")
            check_ownership("workspace-provision", previous | foreign, [{"sandbox": name}])

    def test_save_only_to_new_private_exports_of_the_pinned_stage(self):
        def publish(number):
            self.runner.container.write_text(f'''#!/bin/sh
if [ "$1:$2" = image:inspect ]; then
    printf '%s' '{json.dumps([image(self.stage, number)])}'
else
    printf reached
fi
''')

        publish(1)
        self.prepare()
        (self.runner.state / "operations").mkdir(mode=0o700, exist_ok=True)
        directory = self.runner.state / "operations/export"
        directory.mkdir(mode=0o700)
        output = directory / "image.tar"

        def save(path, stage=self.stage, *, allowed=False):
            result = network.run("container", "image", "save", "--platform", "linux/arm64", "--output",
                                 path, stage, check=False)
            self.assertEqual(result.stdout, "reached" if allowed else "", result.stderr)
            self.assertEqual(result.returncode == 0, allowed)

        with patch.dict(os.environ, TMPDIR=str(directory)):
            save(directory / "archive.tar", allowed=True)
            save(output, allowed=True)
            save(directory / "other.tar")
            save(output, "sbx/ubuntu:latest")
            save(self.runner.state / "image.tar")
            directory.chmod(0o755)
            save(output)
            directory.chmod(0o700)
            publish(2)
            save(output)
            publish(1)
            output.symlink_to(directory / "missing")
            save(output)
        with patch.dict(os.environ, TMPDIR=str(self.runner.workspace)):
            save(self.runner.workspace / "archive.tar")

    def test_guest_tools_must_be_private_files_beside_the_resolved_runtime(self):
        tool = self.source / "runc"
        original = tool.rename(self.source / "original")
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.symlink_to(original)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.unlink()
        original.rename(tool)
        tool.chmod(0o666)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        tool.chmod(0o600)
        self.source.chmod(0o777)
        with self.assertRaises((AssertionError, OSError)):
            self.prepare()
        self.source.chmod(0o700)
        self.prepare()
        runtime = (self.tools / "sbx-runtime").resolve(strict=True)
        for name in ("sbx-guest", "containerd", "containerd-shim-runc-v2", "runc"):
            self.assertEqual((runtime.parent / name).read_bytes(), b"synthetic")
