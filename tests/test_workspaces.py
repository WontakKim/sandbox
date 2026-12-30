from contextlib import ExitStack, chdir, nullcontext, redirect_stderr, redirect_stdout
import errno
import fcntl
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import termios
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from rich.cells import cell_len
from rich.color import Color
from rich.console import Console
from rich.text import Text

import sbx
from sbx.cache import _seed
from sbx.workspace import persistent
from sbx.runtime import ownership
from fixtures import CA, OTHER_CA
from image_fixture import image
from workspace_runtime import interrupt_second_status, isolated_foreground, MOUNTINFO, Container, archive, spawn
from test_launch import redirect_descriptor


def change_last_hex_digit(value):
    return value[:-1] + ("1" if value[-1] == "0" else "0")


class LiveRunnerTests(unittest.TestCase):
    def test_live_runner_blocks_and_reports_vm_mutations_during_exclusion_checks(self):
        from integration_network import NetworkIntegrationTests, run

        runner = NetworkIntegrationTests()
        with tempfile.TemporaryDirectory() as tools, patch.dict(os.environ, PATH=tools):
            for name in ("container", "sbx-runtime"):
                (Path(tools) / name).symlink_to("/bin/echo")
            with runner.prevent_vm_changes():
                self.assertEqual(run("container", "system", "status").stdout.strip(), "system status")
                for verb in ("workspace-verify", "workspace-detached"):
                    self.assertEqual(run("sbx-runtime", verb).stdout.strip(), verb)
            blocked = ["create", "verify", "detached", "workspace-create", "workspace-provision", "workspace-invoke",
                       "workspace-unknown"]
            for tool, action in ([("sbx-runtime", verb) for verb in blocked]
                                 + [("container", verb) for verb in ("start", "exec", "delete")]):
                with self.subTest(action=action), self.assertRaisesRegex(AssertionError, "mutation"):
                    with runner.prevent_vm_changes():
                        self.assertNotEqual(run(tool, action, check=False).returncode, 0)
                self.assertEqual(run(tool, action).stdout.strip(), action)


class InventoryRunnerTests(unittest.TestCase):
    def setUp(self):
        from integration_network import NetworkIntegrationTests

        self.runner = NetworkIntegrationTests()
        self.runner.workspace = Path("/workspace")
        self.runner.disk = "sbx-p-" + "a" * 32
        self.runner.identity = Mock(st_dev=12, st_ino=34)
        self.runner.environment = "d" * 32
        self.runner.active_mode = "off"
        self.summary = {"id": self.runner.disk, "workspace": "/workspace", "access": "rw",
                        "state": "running", "processes": 1, "environment_count": 1}
        self.command = self.enterContext(patch("subprocess.run"))
        self.clock = self.enterContext(patch("integration_network.time"))
        self.clock.monotonic.return_value = 0

    def contention(self, lock):
        code = errno.EWOULDBLOCK
        return f"sbx: cannot lock ~/.sbx/state/locks/{lock}.lock: [Errno {code}] {os.strerror(code)}\n"

    def test_inventory_retries_each_query_independently(self):
        from integration_network import CLI

        key, _ = persistent.project_identity(self.runner.workspace)
        environments = [{"id": "d" * 32, "image": "ubuntu", "trust": "off", "processes": 1,
                         "mode": "shared", "source": "builtin", "notes": []}]
        processes = [{"process_id": "first"}]
        self.command.side_effect = [
            subprocess.CalledProcessError(1, "ls", "[]", self.contention("startup")),
            subprocess.CompletedProcess("ls", 0, json.dumps([self.summary])),
            subprocess.CalledProcessError(1, "ls", "null", self.contention(key)),
            subprocess.CompletedProcess("ls", 0, json.dumps(dict(self.summary, environments=environments))),
            subprocess.CalledProcessError(1, "ps", '[{"state":"unknown"}]', self.contention("disk-12-34")),
            subprocess.CompletedProcess("ps", 0, json.dumps(processes)),
        ]
        self.runner.verify_rows("running", 1)
        self.assertEqual(self.runner.inventory_json("ps", self.runner.disk), processes)
        queries = [("ls",), ("ls", self.runner.disk), ("ps", self.runner.disk)]
        self.assertEqual([call.args[0] for call in self.command.call_args_list],
                         [(*CLI, *query, "--format", "json") for query in queries for _ in range(2)])

    def test_inventory_rejects_non_contention_failures_and_wrong_output(self):
        busy = self.contention("startup")
        for code, diagnostic in ((2, busy), (1, busy + "sbx: failed\n"), (1, "sbx: failed\n" + busy),
                                 (1, self.contention("images")), (1, self.contention("disk-12-35")),
                                 (1, busy.replace(str(errno.EWOULDBLOCK), str(errno.EACCES))), (1, "")):
            with self.subTest(code=code, diagnostic=diagnostic):
                failure = subprocess.CalledProcessError(code, "ls", "[]", diagnostic)
                self.command.side_effect = [failure]
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    self.runner.verify_rows("running", 1)
                self.assertEqual((caught.exception.returncode, caught.exception.stderr), (code, diagnostic))
        for stdout, error in (("invalid", json.JSONDecodeError), (json.dumps([self.summary]), AssertionError)):
            with self.subTest(stdout=stdout):
                self.command.side_effect = [subprocess.CompletedProcess("ls", 0, stdout, busy)]
                with self.assertRaises(error):
                    self.runner.verify_rows("recovery", 0)

    def test_inventory_stops_retrying_at_deadline(self):
        def blocked(*args, **kwargs):
            self.assertLess(self.clock.monotonic(), 30)
            self.assertLessEqual(kwargs["timeout"], 30 - self.clock.monotonic())
            self.clock.monotonic.return_value += 10
            raise subprocess.CalledProcessError(1, "ls", "[]", self.contention("startup"))

        self.command.side_effect = blocked
        with self.assertRaises(subprocess.CalledProcessError):
            self.runner.verify_rows("running", 1)
        self.assertGreater(self.command.call_count, 1)
        self.assertLessEqual(self.clock.monotonic(), 30)


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.home / ".sbx/state"
        self.workspace = self.home / "work $HOME ;'x,readonly=1"
        self.workspace.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=str(self.home / ".config")))
        self.enterContext(patch("shutil.which", side_effect=lambda name: f"/fake/{name}"))
        self.enterContext(patch("signal.signal"))
        self.container = Container()
        self.enterContext(self.container.tools())
        self.enterContext(patch("sbx.runtime.ownership.foreground", isolated_foreground))
        self.run_container = self.enterContext(patch("subprocess.run", side_effect=self.container))

    def calls(self, *actions):
        lines = (self.home / "calls").read_text().splitlines()
        return [args for line in lines if (args := json.loads(line))[0] in actions]

    def test_missing_disk_helper_leaves_no_provision_intent(self):
        with patch("shutil.which", side_effect=lambda name: None if name == "sbx-runtime" else f"/fake/{name}"):
            with self.assertRaisesRegex(SystemExit, "sbx-runtime") as error:
                self.cli("-w", self.workspace)
        self.assertIn("Workspace", str(error.exception))
        self.assertNotIn("persistent disks", str(error.exception))
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/sbx-p-*")))
        self.assertEqual(self.cli("-w", self.workspace), 0)

    def sandbox(self, index=0):
        return self.calls("workspace-provision")[index][1]["sandbox"]

    def root(self, index=0):
        return self.home / ".sbx/runtime" / self.sandbox(index) / "disk.ext4"

    def test_workspace_state_cannot_be_redirected_after_locking(self):
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            target = self.home / "outside"
            target.mkdir(mode=0o700)
            (self.state / "workspaces").symlink_to(target)
            with self.assertRaises(OSError):
                persistent.read_project(state, key)
            with self.assertRaises(OSError):
                persistent.save_project(state, key, {})
            self.assertEqual(list(target.iterdir()), [])

    def test_workspace_exit_is_guest_status_after_gated_cleanup(self):
        self.container.status = 37
        suffix = "private-argument"
        self.assertEqual(self.cli("-w", self.workspace, "--", suffix), 37)
        actions = ["workspace-provision", "workspace-create", "start", "network", "bootstrap", "ensure",
                   "prepare", "release", "status", "clean", "retire", "shutdown", "stop", "delete"]
        calls = [call[0] for call in self.calls(*actions)]
        self.assertIn("status", calls[calls.index("release"):calls.index("clean")])
        self.assertEqual([a for a in calls if a != "status"], [a for a in actions if a != "status"])
        self.assertEqual(self.container.guest_commands[0][1], ["/bin/bash", suffix])
        self.assertNotIn(suffix, (self.home / "calls").read_text())
        self.assertNotIn(suffix, str([call.args[0] for call in self.run_container.call_args_list]))
        self.assertFalse(any(suffix in file.read_text() for file in self.home.glob(".sbx/state/**/*.json")))
        self.assert_no_leases()
        self.assertFalse(self.root().parent.exists())
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
        self.assertEqual(self.calls("delete", "workspace-detached")[-1][0], "workspace-detached")
        self.assertTrue((self.state / "workspaces/share-routes.json").is_file())
        self.assertFalse(list(self.state.glob("*.json")))

    def test_prepared_cold_and_warm_launch_clone_only_after_reservation(self):
        key, _ = persistent.project_identity(self.workspace)
        clones = []

        def check(event):
            if event[0] != "workspace-provision":
                return
            name = event[1]["sandbox"]
            directory = self.state / "workspaces"
            record = json.loads((directory / (key + ".json")).read_bytes())
            self.assertEqual(record["intent"]["operation"], "provision")
            self.assertEqual(record["instance"]["id"], name)
            self.assertEqual(json.loads((directory / (name + ".json")).read_bytes()),
                             {"key": key, "token": record["instance"]["token"]})
            clones.append(event[1])
            for lock in ("images", "prepared"):
                with self.assertRaises(SystemExit), persistent.state_lock(lock, wait=False):
                    self.fail(f"{lock} lock not held during clone")

        self.container.before = check
        with patch("sbx.cache._seed", _seed):
            for _ in range(2):
                self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(len(self.calls("seed-workspace-provision")), 1)
        self.assertEqual(len(self.calls("prepare-image")), 1)
        first, second = clones
        self.assertNotEqual(first["sandbox"], second["sandbox"])
        self.assertEqual(first["source"], second["source"])
        path, = self.home.glob(".sbx/cache/prepared/builtin/*/disk.ext4")
        source = {"device": path.stat().st_dev, "inode": path.stat().st_ino}
        self.assertEqual(first["source"], {"bundle": "builtin/" + path.parent.name, "disk": source})
        self.assertEqual([r["sandbox"] for _, r in self.calls("workspace-create")],
                         [first["sandbox"], second["sandbox"]])
        for _, request in self.calls("workspace-create"):
            self.assertNotEqual(request["disk"], source)
            self.assertFalse((self.home / ".sbx/runtime" / request["sandbox"]).exists())
        self.assertEqual([r.get("prepared") for _, r in self.calls("ensure")], [True, True])
        self.assertEqual([args[-1] for args in self.calls("image") if args[1] == "save"],
                         [first["generation"]["stage"]])

    def test_launch_checks_pinned_images_before_provision_and_with_the_running_guest(self):
        self.assertEqual(self.cli("-w", self.workspace), 0)
        calls = self.calls("workspace-images", "workspace-provision", "workspace-create", "workspace-verify", "release")
        self.assertEqual(calls[0][0], "workspace-images")
        create, = self.calls("workspace-create")
        anchor = create[1]["generation"]
        self.assertEqual(calls[0][1]["generation"], anchor)
        self.assertEqual(calls[0][1]["workload"], anchor)
        checks = [request for action, request in calls[:calls.index(self.calls("release")[0])]
                  if action == "workspace-verify" and "workload" in request]
        self.assertTrue(checks)
        for request in checks:
            self.assertEqual(request["workload"], anchor)
            self.assertEqual({key: request[key] for key in create[1]}, create[1])

    def test_inventory_consumes_its_own_receipt_but_process_replies_wait_for_host_save(self):
        saved = []

        def observe(args):
            if args[0] != "workspace-ack":
                return
            receipt = self.home / (args[1]["operation"] + ".reply")
            result = json.loads(receipt.read_bytes())
            if result["state"] not in ("prepared", "running") or "container" in result:
                return
            record, = self.home.glob(".sbx/state/workspaces/project-*.json")
            current = json.loads(record.read_bytes())
            self.assertIsNone(current["intent"])
            process, = current["processes"].values()
            if result["state"] == "running":
                self.assertEqual(process["stamp"], {key: result[key] for key in ("pid", "start")})
            saved.append(result["state"])

        self.container.before = observe
        self.assertEqual(self.cli("-w", self.workspace), 0)
        inventory = {request["operation"] for _, request in self.calls("workspace-inventory")}
        self.assertTrue(inventory)
        self.assertTrue(inventory.isdisjoint(request["operation"] for _, request in self.calls("workspace-ack")))
        self.assertEqual(saved, ["prepared", "running"])

    def test_gateway_lease_directory_is_synced_before_bootstrap_and_vm_deletion(self):
        operations = self.state / "operations"
        synced = set()
        fsync = os.fsync

        def sync(fd):
            fsync(fd)
            if operations.exists() and os.path.samefile(operations, fd):
                synced.clear()
                synced.update(operations.glob("*.lease"))

        def observe(args):
            if args[0] == "bootstrap":
                run = self.calls("start")[0][1]
                self.assertIn(operations / f"network-{run}.lease", synced)
            elif args[0] == "delete":
                self.assertEqual(synced, set())

        self.container.before = observe
        with patch("os.fsync", side_effect=sync):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertTrue(self.calls("bootstrap"))
        self.assertEqual(synced, set())

    def test_gate_only_releases_under_matching_live_durable_proof(self):
        releases = []

        def observe(args):
            if args[0] != "release":
                return
            process = args[1]["process"]
            project, = self.home.glob(".sbx/state/workspaces/project-*.json")
            record = json.loads(project.read_text())
            scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
            proof = record["processes"][process]["proof"]
            state = os.open(self.state, os.O_DIRECTORY)
            try:
                self.assertIs(ownership.check_lease(state, scope, process, proof), ownership.Ownership.LIVE)
            finally:
                os.close(state)
            self.assertEqual(record["intent"]["process"], process)
            self.assertEqual(record["intent"]["id"], self.calls("workspace-release")[-1][1]["operation"])
            self.assertNotIn(proof["token"], (self.home / "calls").read_text())
            releases.append(process)

        self.container.before = observe
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(releases, [self.calls("prepare")[0][1]["process"]])

    def test_installed_version_metadata_must_be_readable(self):
        root = self.home / "libexec"
        root.mkdir()
        with patch("sbx.version.__file__", str(root / "sbx/version.py")):
            for data in (None, "[", "[project]", "project = 42"):
                if data is not None:
                    (root / "pyproject.toml").write_text(data)
                with self.subTest(data=data), self.assertRaisesRegex(SystemExit, "version"):
                    self.cli("--version")
        with (
            patch("sbx.version.__file__", str(self.home / "site-packages/sbx/version.py")),
            patch("importlib.metadata.version", return_value="3.12.0"),
        ):
            self.assertEqual(self.cli("--version"), 0)
            self.assertEqual(self.output.getvalue(), "sbx 3.12.0\n")

    def test_invalid_installed_version_cannot_create_unreadable_run_state(self):
        root = self.home / "libexec"
        root.mkdir()
        project = root / "pyproject.toml"
        with patch("sbx.version.__file__", str(root / "sbx/version.py")):
            project.write_text('[project]\nversion = "invalid"\n')
            with self.assertRaisesRegex(SystemExit, "version"):
                self.cli("-w", self.workspace)
            self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
            project.write_text('[project]\nversion = "10.20.30"\n')
            self.assertEqual(self.cli("--version"), 0)
            self.assertEqual(self.output.getvalue(), "sbx 10.20.30\n")
            self.assertEqual(self.cli("-w", self.workspace), 0)

    def test_runtime_version_belongs_to_one_workspace_run(self):
        self.assertEqual(self.cli("--version"), 0)
        version = self.output.getvalue().split()[1]
        first, release = self.hold_guest()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        record = json.loads(project.read_text())
        self.assertEqual(record["runtime_version"], version)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        joined = json.loads(project.read_text())
        self.assertEqual((joined["run_id"], joined["runtime_version"]), (record["run_id"], version))
        release.unlink()
        self.finish(first, 0)
        self.assertFalse(project.exists())

    def test_workspace_recipe_native_checks_preserve_ordinary_and_trust_scope(self):
        for trusted in (False, True):
            with self.subTest(trusted=trusted):
                workspace = self.home / ("trusted" if trusted else "ordinary")
                recipe = workspace / ".sbx/Containerfile"
                recipe.parent.mkdir(parents=True)
                recipe.write_text("FROM ubuntu:24.04\n")
                if trusted:
                    self.enable_roots()
                self.assertEqual(self.cli("-w", workspace), 0)
                name = self.sandbox(-1)
                cold = [request for _, request in self.calls("workspace-images") if request["sandbox"] == name]
                joined = [request for _, request in self.calls("workspace-verify")
                          if request["sandbox"] == name and "workload" in request]
                self.assertTrue(cold and joined)
                info = workspace.stat()
                key = persistent.workspace_image_name(workspace, info.st_dev, info.st_ino)
                clone = self.calls("workspace-provision")[-1][1]
                self.assertRegex(clone["source"]["bundle"], rf"^workspace/{key}/[0-9a-f]{{64}}$")
                ensured = self.calls("ensure")[-1][1]
                self.assertTrue(ensured["prepared"])
                self.assertEqual(ensured["identity"], cold[0]["workload"]["identity"])
                for request in cold + joined:
                    self.assertEqual("base" in request, trusted)
                    ordinary = request["base"] if trusted else request["workload"]
                    self.assertRegex(ordinary["stage"], rf"^sbx/{key}:[0-9a-f]{{32}}$")
                    self.assertEqual(request["workload"], cold[0]["workload"])
                    if trusted:
                        self.assertRegex(request["workload"]["stage"], r"^sbx/sbx-trust:[0-9a-f]{64}-[0-9a-f]{32}$")

    def test_workspace_recipe_shows_workspace_as_the_image_not_an_internal_key(self):
        directory = self.workspace / ".sbx"
        directory.mkdir()
        (directory / "Containerfile").write_text("FROM ubuntu:24.04\n")
        self.hold_guest()
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        environment, = json.loads(self.output.getvalue())["environments"]
        self.assertEqual((environment["image"], environment["source"]), ("workspace", "workspace"))
        self.assertEqual(self.cli("ps", "--image", "workspace", "--format", "json"), 0)
        process, = json.loads(self.output.getvalue())
        self.assertEqual((process["image"], process["environment_id"]), ("workspace", environment["id"]))
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop(self.sandbox(), "n\n")
        self.assertNotIn("workspace-", self.errors.getvalue())

    def test_workspace_recipe_change_builds_but_never_replaces_a_running_environment(self):
        directory = self.workspace / ".sbx"
        directory.mkdir()
        recipe = directory / "Containerfile"
        recipe.write_text("FROM ubuntu:24.04\n")
        first, release = self.hold_guest()
        before = self.calls("build")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("build"), before)
        recipe.write_text("FROM ubuntu:24.04\nRUN true\n")
        for _ in range(2):
            with self.assertRaisesRegex(SystemExit, r"(?i)generation.*(close|end|exit)"):
                self.cli("-w", self.workspace)
            self.assertEqual(len(self.calls("build")), len(before) + 1)
            self.assertEqual(len(self.calls("ensure")), 1)
            self.assertEqual(len(self.calls("prepare")), 2)
            self.assertFalse(self.calls("retire", "shutdown", "stop"))
        release.unlink()
        self.finish(first, 0)

    def test_explicit_rebuild_cannot_switch_an_active_builtin(self):
        first, release = self.hold_guest()
        self.assertEqual(self.cli("build", "ubuntu"), 0)
        with self.assertRaisesRegex(SystemExit, r"(?i)generation.*(close|end|exit)"):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assertFalse(self.calls("retire", "shutdown", "stop"))
        release.unlink()
        self.finish(first, 0)

    def test_two_images_reuse_only_their_own_container_on_one_workspace_vm(self):
        first, release = self.hold_guest()
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(len(self.calls("ensure")), 1)
        self.assertFalse(self.calls("retire", "stop"))
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        a, b = [request for _, request in self.calls("ensure")]
        self.assertNotEqual(a["slot"], b["slot"])
        self.assertNotEqual(a["identity"], b["identity"])
        self.assertNotEqual(a["container"], b["container"])
        self.assertEqual([r["container"] for _, r in self.calls("prepare")],
                         [a["container"], a["container"], b["container"]])
        self.assertEqual(self.calls("retire"), [["retire", {"container": b["container"]}]])
        self.assertFalse(self.calls("shutdown", "stop"))
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        self.assertEqual(set(json.loads(project.read_text())["slots"]), {a["slot"]})
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        _, fresh = self.calls("ensure")[-1]
        self.assertNotIn(fresh["slot"], (a["slot"], b["slot"]))
        self.assertTrue(fresh["create"])
        self.assertTrue(a["prepared"])
        self.assertFalse(b.get("prepared"))
        self.assertTrue(fresh.get("prepared"))
        imported = [args[-1] for args in self.calls("image") if args[1] == "save"]
        verified = {r["workload"]["stage"] for _, r in self.calls("workspace-verify")
                    if r.get("workload", {}).get("identity") == b["identity"]}
        self.assertEqual(len(verified), 1)
        self.assertEqual(imported, list(verified))
        release.unlink()
        self.finish(first, 0)
        self.assertEqual([r["container"] for _, r in self.calls("retire")],
                         [b["container"], fresh["container"], a["container"]])
        for action in ("workspace-provision", "workspace-create", "start", "network", "shutdown", "stop", "delete"):
            self.assertEqual(len(self.calls(action)), 1)

    def test_isolated_launches_never_join_or_become_the_shared_environment(self):
        self.share_file(".codex/AGENTS.md")
        first = self.process("codex", "-i", "-w", self.workspace, WAIT="guest", NAME="first")
        first_marker = self.wait_for(first, "first")
        shared = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="shared")
        shared_marker = self.wait_for(shared, "shared")
        second = self.process("shell", "--isolated", "codex", "-w", self.workspace, WAIT="guest", NAME="second")
        second_marker = self.wait_for(second, "second")
        self.assertEqual(self.cli("shell", "codex", "-w", self.workspace), 0)
        a, b, c = [request for _, request in self.calls("ensure")]
        for key in ("container", "slot"):
            self.assertEqual(len({a[key], b[key], c[key]}), 3)
        for request in (a, b, c):
            self.assertTrue(request["create"])
            self.assertEqual(request["identity"], a["identity"])
            self.assertEqual([m["destination"] for m in request["mounts"]], ["/home/sandbox/.codex/AGENTS.md"])
        self.assertEqual([r["container"] for _, r in self.calls("prepare")],
                         [a["container"], b["container"], c["container"], b["container"]])
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        details = json.loads(self.output.getvalue())
        self.assertEqual((details["environment_count"], details["processes"]), (3, 3))
        self.assertCountEqual([(r["id"], r["mode"], r["processes"]) for r in details["environments"]],
                              [(a["slot"], "isolated", 1), (b["slot"], "shared", 1), (c["slot"], "isolated", 1)])
        self.assertEqual(self.cli("ps", "--format", "json"), 0)
        self.assertCountEqual([(r["environment_id"], r["command"]) for r in json.loads(self.output.getvalue())],
                              [(a["slot"], "codex"), (b["slot"], "codex"), (c["slot"], "bash")])
        self.assertFalse(self.calls("retire"))
        for child, marker in ((first, first_marker), (shared, shared_marker), (second, second_marker)):
            self.assertFalse(self.calls("shutdown", "stop"))
            marker.unlink()
            self.finish(child, 0)
        self.assertEqual([r["container"] for _, r in self.calls("retire")], [r["container"] for r in (a, b, c)])
        self.assertEqual(len(self.calls("network")), 1)
        self.assert_boots(1)

    def test_isolated_prepared_shell_and_late_image_reuse_only_pins_after_cache_removal(self):
        peer, release = self.hold_guest()
        cache = self.home / ".sbx/cache"
        if cache.exists():
            cache.rename(self.home / "evicted")
        self.assertEqual(self.cli("shell", "ubuntu", "-i", "-w", self.workspace), 0)
        self.assertEqual(self.cli("codex", "-i", "-w", self.workspace), 0)
        self.assertEqual(self.cli("shell", "codex", "-i", "-w", self.workspace), 0)
        shared, shell, late, fresh = [r for _, r in self.calls("ensure")]
        self.assertEqual([r.get("prepared", False) for r in (shared, shell, late, fresh)], [True, True, False, True])
        self.assertEqual(shared["identity"], shell["identity"])
        self.assertEqual(late["identity"], fresh["identity"])
        self.assertNotEqual(shared["identity"], late["identity"])
        self.assertEqual([cmd for _, cmd in self.container.guest_commands], [["/bin/bash"], ["codex"], ["/bin/bash"]])
        for field in ("slot", "container"):
            self.assertEqual(len({r[field] for r in (shared, shell, late, fresh)}), 4)
        self.assertEqual([r["container"] for _, r in self.calls("retire")],
                         [r["container"] for r in (shell, late, fresh)])
        exported, = [args for args in self.calls("image") if args[1] == "save"]
        self.assertRegex(exported[-1], r"^sbx/codex:[0-9a-f]{32}$")
        self.assertEqual(Path(exported[-2]).parent.parent, self.state / "operations")
        self.assertFalse(cache.exists())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        release.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_isolated_environment_keeps_trust_and_generation_fences_for_both_modes(self):
        roots = self.enable_roots()
        peer = self.process("-i", "-w", self.workspace, WAIT="guest")
        marker = self.wait_for(peer, "guest")
        before = self.calls("build")
        roots.write_bytes(OTHER_CA)
        for flags in ((), ("shell", "-i")):
            with self.assertRaisesRegex(SystemExit, "stale trust"):
                self.cli(*flags, "-w", self.workspace)
        self.assertEqual(self.calls("build"), before)
        roots.write_bytes(CA)
        self.assertEqual(self.cli("build", "ubuntu"), 0)
        for flags in ((), ("shell", "-i")):
            with self.assertRaisesRegex(SystemExit, "generation"):
                self.cli(*flags, "-w", self.workspace)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assertFalse(self.calls("retire", "shutdown", "stop"))
        marker.unlink()
        self.finish(peer, 0)

    def test_isolated_shell_cannot_bypass_active_access_review(self):
        self.hold_guest()
        self.share_file(".codex/AGENTS.md")
        for flags, reason in ((("codex",), "stale shares"), (("--no-config",), "config"),
                              (("-r", 8000), "network")):
            with self.subTest(flags=flags), self.assertRaisesRegex(SystemExit, reason):
                self.cli("shell", "-i", *flags, "-w", self.workspace)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assertFalse(self.calls("retire", "shutdown", "stop"))

    def test_isolated_launch_cannot_ignore_changed_environment_access(self):
        self.share_file(".ssh/known_hosts")
        self.hold_guest()
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            task, = record["tasks"].values()
            self.assertTrue(task["shares"])
            task["shares"] = {}
            persistent.save_project(state, key, record)
        for flags in ((), ("-i",)):
            with self.subTest(flags=flags), self.assertRaisesRegex(SystemExit, "changed Environment access"):
                self.cli(*flags, "-w", self.workspace)
        self.assertEqual(len(self.calls("ensure")), 1)
        self.assertFalse(self.calls("clean", "retire", "stop"))

    def test_shell_process_record_cannot_report_arguments_or_an_unrelated_command(self):
        peer = self.process("shell", "codex", "-w", self.workspace, WAIT="guest")
        self.wait_for(peer, "guest")
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            owner, = record["processes"].values()
            for command in ("bash -c private-argument", "unrelated", "/bin/bash"):
                owner["command"] = command
                persistent.save_project(state, key, record)
                with self.subTest(command=command), self.assertRaisesRegex(SystemExit, "invalid"):
                    persistent.read_project(state, key)

    def test_isolated_environment_cannot_record_multiple_processes(self):
        self.hold_guest()
        self.hold_guest("peer")
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            slot, = record["slots"].values()
            slot["mode"] = "isolated"
            persistent.save_project(state, key, record)
            with self.assertRaisesRegex(SystemExit, "invalid"):
                persistent.read_project(state, key)

    def test_prepared_other_builtin_can_start_on_the_clone_after_cache_removal(self):
        self.assertEqual(self.cli("build", "codex"), 0)
        peer, release = self.hold_guest()
        self.assertTrue((self.home / ".sbx/cache").is_dir())
        (self.home / ".sbx/cache").rename(self.home / "removed-cache")
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assertEqual([r.get("prepared") for _, r in self.calls("ensure")], [True, True])
        self.assertFalse([args for args in self.calls("image") if args[1] == "save"])
        self.assertFalse((self.home / ".sbx/cache").exists())
        release.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_prepared_late_membership_requires_the_exact_index_even_for_same_manifest(self):
        peer, release = self.hold_guest()
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assertEqual(self.cli("build", "codex"), 0)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        _, first, second = [r for _, r in self.calls("ensure")]
        self.assertEqual(first["identity"]["manifest"], second["identity"]["manifest"])
        self.assertNotEqual(first["identity"]["index"], second["identity"]["index"])
        self.assertFalse(first.get("prepared") or second.get("prepared"))
        self.assertEqual(len([args for args in self.calls("image") if args[1] == "save"]), 2)
        release.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_failed_late_export_does_not_submit_or_leave_a_slot_intent_or_image(self):
        peer, release = self.hold_guest()
        project, = self.state.glob("workspaces/project-*.json")
        before = json.loads(project.read_bytes())

        def fail_export(event):
            if event[:2] == ["image", "save"]:
                raise OSError

        with (patch.object(self.container, "before", fail_export),
              self.assertRaisesRegex(SystemExit, "container image")):
            self.cli("codex", "-w", self.workspace)
        after = json.loads(project.read_bytes())
        for field in ("intent", "slots", "tasks", "images"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(len(self.calls("ensure")), 1)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assertFalse(self.calls("ensure")[-1][1].get("prepared"))
        release.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_prepared_late_import_recovers_saved_success_and_commits_before_ack(self):
        peer, release = self.hold_guest()
        project, = self.state.glob("workspaces/project-*.json")

        def lose_reply(event):
            if event[0] == "workspace-observe" and json.loads(project.read_bytes())["intent"]:
                raise KeyboardInterrupt

        with patch.object(self.container, "before", lose_reply), self.assertRaises(KeyboardInterrupt):
            self.cli("codex", "-w", self.workspace)
        pending = json.loads(project.read_bytes())
        self.assertEqual(pending["intent"]["operation"], "ensure")
        late = self.calls("ensure")[-1][1]
        self.assertNotIn(late["identity"], pending["images"])
        committed = []

        def check_ack(event):
            if event[0] == "workspace-ack" and event[1]["operation"] == pending["intent"]["id"]:
                committed.append(json.loads(project.read_bytes()))

        with patch.object(self.container, "before", check_ack):
            self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        saved, = committed
        self.assertIsNone(saved["intent"])
        self.assertIn(late["identity"], saved["images"])
        self.assertIn(late["container"], saved["tasks"])
        self.assertTrue(self.calls("ensure")[-1][1].get("prepared"))
        self.assertEqual(len([args for args in self.calls("image") if args[1] == "save"]), 1)
        release.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_changing_active_config_mode_requires_a_reviewed_restart(self):
        self.hold_guest()
        for args in (("--no-config",), ("--no-config", "codex")):
            with self.assertRaisesRegex(SystemExit, "config"):
                self.cli(*args, "-w", self.workspace)
        for answers in (["2\n"], ["1\n", "n\n"]):
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(answers, "--no-config")
            self.assertIn("--no-config", self.errors.getvalue())
            self.assertNotIn("Continue", self.errors.getvalue())
            self.assertFalse(self.calls("stop", "clean"))
        self.assertEqual(self.launch_with_answers(["1\n", "y\n"], "--no-config"), 0)
        self.assert_boots(2)
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        for _, request in self.calls("workspace-provision"):
            self.assertRegex(request.get("source", {}).get("bundle", ""), r"^builtin/[a-f0-9]{64}$")
        self.assertEqual([r.get("prepared") for _, r in self.calls("ensure")], [True, True])
        self.assertNotEqual(self.sandbox(), self.sandbox(-1))
        self.assertFalse(self.root().exists())
        self.assertEqual(len({fields["slot"] for _, fields in self.calls("ensure")}), 2)

    def test_join_hides_another_tools_approved_mounts_without_expanding_access(self):
        self.share_file(".claude/settings.json")
        self.share_file(".ssh/known_hosts")
        self.share_settings("claude: {settings: true}")
        peer = self.process("claude", "-w", self.workspace, WAIT="guest")
        marker = self.wait_for(peer, "guest")
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        physical, = self.calls("workspace-create")
        self.assert_share_flags(physical, files=[".claude/settings.json", ".ssh/known_hosts"])
        claude, ubuntu = [fields["mounts"] for _, fields in self.calls("ensure")]
        self.assertCountEqual([m["destination"] for m in claude],
                              ["/home/sandbox/.claude/settings.json", "/home/sandbox/.ssh/known_hosts"])
        self.assertEqual([m["destination"] for m in ubuntu], ["/home/sandbox/.ssh/known_hosts"])
        marker.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def reconcile(self, scope, observe=None):
        return persistent.reconcile(scope, observe or (lambda state, process, proof:
                                   ownership.check_lease(state, scope, process, proof)))

    def test_reaper_preserves_records_and_exits_only_after_verified_vm_loss(self):
        child, _ = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        before = project.read_bytes()
        with patch.object(persistent.Workspace, "inspect", side_effect=SystemExit("inspection unavailable")):
            self.assertTrue(self.reconcile(scope))
        self.assertEqual(project.read_bytes(), before)
        self.container.receipt = b"bad status"
        self.assertTrue(self.reconcile(scope))
        self.assertTrue(self.calls("status"))
        self.assertIsNone(child.poll())
        self.disconnect_gateway(scope.generation)
        row = json.loads(self.disk().read_text())
        row["status"]["state"] = "stopped"
        self.disk().write_text(json.dumps(row))
        for state in ("stopped", "absent"):
            with self.subTest(state=state):
                if state == "absent":
                    self.disk().unlink()
                self.assertFalse(self.reconcile(scope))
                self.assertEqual(project.read_bytes(), before)
                self.assertFalse(self.calls("clean", "retire", "stop", "delete"))
                self.assertTrue(list(self.state.glob("operations/owner-*.lease")))

    def test_ambiguous_release_never_replays_or_retires_until_its_exact_reply(self):
        saved = []

        def interrupt(command, packet, permit):
            result = self.container.exchange(command, packet, permit)
            if command[1] == "workspace-release":
                reply = self.home / (json.loads(packet)["operation"] + ".reply")
                saved.append((reply, reply.read_bytes()))
                reply.unlink()
                raise KeyboardInterrupt
            return result

        with patch("sbx.runtime.workspace._exchange", interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        reply, contents = saved[0]
        (self.home / ("a" * 32 + ".reply")).write_bytes(contents)
        self.assertTrue(self.reconcile(scope))
        self.assertFalse(self.calls("clean", "retire", "stop", "delete"))
        reply.write_bytes(contents)
        for _ in range(3):
            if not self.reconcile(scope):
                break
        self.assertEqual(len(self.calls("release")), 1)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assert_retired(1)
        self.assertFalse(reply.exists())
        self.assert_no_leases()

    def test_transient_guest_status_loss_does_not_release_the_owner_or_use_attach_exit(self):
        self.container.transport = -9
        self.container.status = 37
        attempts = []

        def transient(action, result):
            if action == "status":
                attempts.append(action)
                if len(attempts) == 1:
                    return {"state": "invalid"}
            return result

        self.container.mutate = transient
        self.assertEqual(self.cli("-w", self.workspace), 37)
        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(len(self.calls("release")), 1)
        self.assert_retired(1)

    def test_main_exit_while_monitor_reconnects_outlives_early_or_late_streams(self):
        first, marker = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]

        def unknown(*_):
            return ownership.Ownership.UNKNOWN

        self.assertTrue(self.reconcile(scope, unknown))
        self.assertFalse(self.calls("clean", "retire"))
        (self.home / process).write_text("143")
        for _ in range(3):
            if not self.reconcile(scope, unknown):
                break
        self.assert_retired(1)
        self.assertIsNone(first.poll())
        marker.unlink()
        self.finish(first, 143)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assertFalse(list(self.home.glob(".sbx/state/operations/exit-*.json")))

    def test_reaper_recovery_retires_only_the_verified_idle_image(self):
        first, marker = self.hold_guest()
        second = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other")
        self.wait_for(second, "other")
        second.kill()
        self.finish(second, -9)
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        task = self.calls("ensure")[1][1]["container"]

        def interrupt(command, **options):
            result = self.container(command, **options)
            if command[1] == "workspace-invoke" and self.calls("clean"):
                raise KeyboardInterrupt
            return result

        with patch("subprocess.run", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.reconcile(scope)
        self.assertTrue(self.reconcile(scope))
        self.assertEqual(len(self.calls("clean")), 1)
        self.assertEqual(self.calls("retire"), [["retire", {"container": task}]])
        self.assertFalse(self.calls("stop", "shutdown"))
        marker.unlink()
        self.finish(first, 0)
        self.assert_retired(1)

    def test_unsubmitted_prepare_never_strands_a_process_or_releases_the_gate(self):
        def no_transfer(command, packet, permit):
            self.assertEqual(command[1], "workspace-prepare")
            raise OSError

        with patch("sbx.runtime.workspace._exchange", no_transfer), self.assertRaisesRegex(SystemExit, "not submitted"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("prepare", "release"))
        self.assert_no_leases()
        self.assert_retired(1)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)

    def test_interrupted_ensure_recovers_only_the_matching_saved_reply_on_next_entry(self):
        pending = []

        def delayed(command, **options):
            if command[1] == "workspace-invoke":
                op = json.loads(options["input"])["operation"]
                if json.loads((self.home / (op + ".json")).read_text())["action"] == "ensure":
                    pending.append((command, options))
                    raise KeyboardInterrupt
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=delayed), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        for argv in (("-w", self.workspace), ("stop", "--force", self.sandbox())):
            with self.assertRaisesRegex(SystemExit, "unresolved ensure"):
                self.cli(*argv)
        self.assertFalse(self.calls("ensure", "prepare", "shutdown", "stop"))
        command, options = pending[0]
        self.container(command, **options)
        with self.assertRaisesRegex(SystemExit, "sbx stop"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("prepare"))
        self.assertEqual(self.cli("stop", self.sandbox()), 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("ensure")), 2)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assert_boots(2)

    def test_pending_ensure_fences_shutdown_but_not_another_process_exit(self):
        master, terminal = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, terminal)
        first = self.process("-w", self.workspace, WAIT="guest", stderr=terminal, NO_COLOR="1")
        marker = self.home / "guest"
        deadline = time.monotonic() + 4
        while not marker.exists():
            self.assertLess(time.monotonic(), deadline)
            if select.select([master], [], [], 0.05)[0]:
                os.read(master, 16384)
        saved = []

        def interrupt(command, **options):
            if command[1] == "workspace-invoke":
                op = json.loads(options["input"])["operation"]
                if json.loads((self.home / (op + ".json")).read_text())["action"] == "ensure":
                    saved.append((command, options))
                    raise KeyboardInterrupt
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("codex", "-w", self.workspace)
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        self.assertTrue(self.reconcile(scope))
        self.assertFalse(self.calls("clean", "stop"))
        marker.unlink()
        self.finish(first, 0)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assertFalse(self.calls("shutdown", "stop", "delete"))
        output = b""
        while select.select([master], [], [], 0)[0]:
            output += os.read(master, 16384)
        self.assertNotIn(b"Stopped", output)
        command, options = saved[0]
        self.container(command, **options)
        for _ in range(3):
            if not self.reconcile(scope):
                break
        self.assert_retired(1)
        self.assertEqual(len(self.calls("ensure")), 2)
        self.assertEqual(len(self.calls("retire")), 2)

    def test_unmatched_ownership_cannot_release_a_gate_or_retire_a_task(self):
        first, marker = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]
        lease = self.home / ".sbx/state" / "operations" / f"owner-{process}.lease"
        saved = lease.rename(self.home / "proof")
        lease.touch(mode=0o600)
        self.assertTrue(self.reconcile(scope))
        self.assertFalse(self.calls("clean", "stop", "retire"))
        for argv in (("-w", self.workspace), ("stop", scope.vm_id, "--force"), ("stop", "-f", scope.vm_id)):
            with self.assertRaisesRegex(SystemExit, "uncertain"):
                self.cli(*argv)
        self.assertEqual(len(self.calls("release")), 1)
        saved.replace(lease)
        marker.unlink()
        self.finish(first, 0)

    def test_live_inventory_must_match_slot_digests_task_stamp_and_process_set(self):
        first, marker = self.hold_guest()
        for field in ("pid", "start", "processes", "manifest"):
            def stale(action, response):
                if action == "inventory":
                    if field == "manifest":
                        response["slots"][0]["identity"][field] = "sha256:" + "b" * 64
                    else:
                        response["containers"][0][field] = {"pid": 8, "start": "81", "processes": []}[field]
                return response

            self.container.mutate = stale
            with self.subTest(field=field), self.assertRaisesRegex(SystemExit, "inventory"):
                self.cli("-w", self.workspace)
            self.assertEqual(self.cli("ls", "--running", "--format", "json"), 1)
            self.assertEqual(json.loads(self.output.getvalue()), [])
            self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 1)
            self.assert_inventory_row(self.sandbox(), "unknown", None)
            self.assertEqual(len(self.calls("release")), 1)
            self.assertFalse(self.calls("clean", "retire", "stop"))
        marker.unlink()
        self.finish(first, 0)

    def test_guest_prepare_or_gate_rejection_is_cancelled_not_retried(self):
        for action in ("prepare", "release"):
            with self.subTest(action=action), patch.object(self.container, "guest_error", action):
                with self.assertRaisesRegex(SystemExit, "target"):
                    self.cli("-w", self.workspace)
                self.assertFalse(self.container.guest_commands)
                self.assert_no_leases()
                self.assertFalse(self.root(-1).exists())
        self.assertEqual(len(self.calls("prepare")), 2)
        self.assertEqual(len(self.calls("release")), 1)
        self.assertEqual(len(self.calls("clean")), 2)
        self.assert_boots(2)
        self.assertFalse(list(self.home.glob(".sbx/state/operations/exit-*.json")))

    def test_delayed_clean_is_not_replayed_or_replaced_by_an_inventory_absence(self):
        saved = []

        def lose_reply(command, **options):
            done = self.container(command, **options)
            if command[1] == "workspace-invoke" and self.calls("clean"):
                op = json.loads(options["input"])["operation"]
                path = self.home / (op + ".reply")
                saved.append((path, path.read_bytes()))
                path.unlink()
                raise KeyboardInterrupt
            return done

        with patch("subprocess.run", side_effect=lose_reply), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        name = self.sandbox()
        for argv in (("-w", self.workspace), ("stop", "--force", name)):
            with self.assertRaisesRegex(SystemExit, "unresolved clean"):
                self.cli(*argv)
        self.assertFalse(self.calls("retire", "stop", "delete"))
        path, contents = saved[0]
        path.write_bytes(contents)
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        before = project.read_bytes()
        for target in ("--all", name):
            with self.assertRaises(SystemExit):
                self.force_stop(target, "\n")
            self.assertEqual(project.read_bytes(), before)
            self.assertEqual(path.read_bytes(), contents)
        self.confirm("stop", "--force", name)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assert_boots(1)
        self.assert_no_leases()

    def test_lost_cli_after_prepare_intent_fences_unconfirmed_submission(self):
        def interrupt(command, packet, permit):
            if command[1] == "workspace-prepare":
                raise KeyboardInterrupt
            return self.container.exchange(command, packet, permit)

        with patch("sbx.runtime.workspace._exchange", interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        self.assertTrue(self.reconcile(scope))
        self.assertFalse(self.calls("release", "retire", "stop"))
        with self.assertRaisesRegex(SystemExit, "unresolved prepare"):
            self.cli("-w", self.workspace)

    def test_runtime_version_requires_a_run_and_a_release_number(self):
        first, release = self.hold_guest()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            original = persistent.read_project(state, project.stem)
            record = original.copy()
            del record["runtime_version"]
            persistent.save_project(state, project.stem, record)
            self.assertNotIn("runtime_version", persistent.read_project(state, project.stem))
            for value in (None, 1, "", "1.2", "01.2.3", "1.2.3\n"):
                persistent.save_project(state, project.stem, dict(record, runtime_version=value))
                with self.subTest(value=value), self.assertRaisesRegex(SystemExit, "invalid"):
                    persistent.read_project(state, project.stem)
            persistent.save_project(state, project.stem, original)
        release.unlink()
        self.finish(first, 0)
        self.leave_detached_workspace()
        with persistent.state_lock(project.stem) as state:
            stopped = persistent.read_project(state, project.stem)
            persistent.save_project(state, project.stem, dict(stopped, runtime_version="10.20.30"))
            with self.assertRaisesRegex(SystemExit, "invalid"):
                persistent.read_project(state, project.stem)

    def test_unknown_record_shape_and_stamp_cannot_be_reused_or_removed(self):
        self.hold_guest()
        file, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(file.stem) as state:
            original = persistent.read_project(state, file.stem)
            process, = original["processes"]
            task, = original["tasks"]
            for domain, key, change in (("tasks", task, {"pid": True}), ("tasks", task, {"start": "bad"}),
                                        ("processes", process, {"stamp": {"pid": True, "start": "0"}}),
                                        ("processes", process, {"proof": {}})):
                record = json.loads(json.dumps(original))
                record[domain][key].update(change)
                persistent.save_project(state, file.stem, record)
                with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "invalid"):
                    persistent.read_project(state, file.stem)
            persistent.save_project(state, file.stem, original)
        self.assertFalse(self.calls("stop", "delete"))

    def test_live_sibling_survives_reaper_loss_during_another_tasks_status(self):
        first, _ = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        second = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other", STATUS="37")
        other = self.wait_for(second, "other")
        first.kill()
        self.finish(first, -9)
        original, sibling = [request["process"] for _, request in self.calls("release")]

        def crash(args):
            if args[0] == "status" and args[1]["process"] == original:
                raise KeyboardInterrupt

        with patch.object(self.container, "before", crash), self.assertRaises(KeyboardInterrupt):
            self.reconcile(scope)
        self.assertIsNone(second.poll())
        self.assertTrue(other.exists())
        self.assertFalse(self.calls("clean", "retire", "shutdown"))
        self.assertTrue(self.reconcile(scope))
        self.assertEqual([r["process"] for _, r in self.calls("clean")], [original])
        self.assertIsNone(second.poll())
        other.unlink()
        self.finish(second, 37)
        self.assertEqual([r["process"] for _, r in self.calls("clean")], [original, sibling])
        self.assert_retired(1)

    def test_task_control_error_does_not_mask_another_owners_loss(self):
        first, marker = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        second = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other")
        self.wait_for(second, "other")
        second.kill()
        self.finish(second, -9)
        original, sibling = [request["process"] for _, request in self.calls("release")]

        def failure(action, result):
            if action == "status" and self.calls("status")[-1][1]["process"] == original:
                return {"state": "error", "error": "context deadline exceeded"}
            return result

        self.container.mutate = failure
        self.assertTrue(self.reconcile(scope))
        self.assertEqual([r["process"] for _, r in self.calls("clean")], [sibling])
        self.assertIsNone(first.poll())
        marker.unlink()
        self.finish(first, 0)
        self.assert_retired(1)

    def test_attach_eof_and_a_slow_status_service_are_not_owner_loss(self):
        self.container.status = 37
        attempts = []

        def transient(action, result):
            if action == "status":
                attempts.append(action)
                if len(attempts) <= 5:
                    return {"state": "error", "error": "context deadline exceeded"}
            return result

        self.container.mutate = transient
        self.assertEqual(self.cli("-w", self.workspace), 37)
        self.assertGreaterEqual(len(attempts), 6)
        self.assertEqual(len(self.calls("release")), 1)
        self.assert_retired(1)

    def test_published_owner_is_never_ambiguous_about_prepare_submission(self):
        replace = os.replace
        published = []

        def inspect(source, destination, **options):
            replace(source, destination, **options)
            if str(destination).startswith("project-"):
                record = json.loads((self.home / ".sbx/state/workspaces" / destination).read_text())
                if record["processes"] and not published:
                    published.append(record)

        with patch("os.replace", side_effect=inspect):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        first, = published
        process, = first["processes"]
        self.assertIsNotNone(first["intent"])
        self.assertEqual(first["intent"]["operation"], "prepare")
        self.assertEqual(first["intent"]["process"], process)

    def test_stop_preview_covers_all_active_images(self):
        self.hold_guest()
        self.wait_for(self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other"), "other")
        name = self.sandbox()
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop(name, "n\n")
        warning = Text.from_ansi(self.errors.getvalue()).plain
        for label in (name, "codex", "ubuntu", "host", "Environments: 2", "Active Processes: 2", "discard"):
            self.assertIn(label, warning)
        self.assertTrue(self.root().exists())

    def test_failed_reply_unlink_cannot_cancel_a_released_process(self):
        self.container.status = 37
        refused = []

        def fail_ack(command, **options):
            if command[1] == "workspace-ack" and self.calls("release") and not refused:
                refused.append(json.loads(options["input"])["operation"])
                return subprocess.CompletedProcess(command, 1, b"", b"private-marker")
            return self.container(command, **options)

        self.run_container.side_effect = fail_ack
        self.assertEqual(self.cli("-w", self.workspace), 37)
        self.assertTrue(refused)
        self.assertNotIn("private-marker", self.errors.getvalue())
        self.assertIn("reply", self.errors.getvalue())
        self.assertEqual(len(self.calls("release")), 1)
        self.assert_retired(1)

    def test_live_cli_recovers_exact_guest_cleanup_after_lost_transport_reply(self):
        self.container.status = 37
        interrupted = []

        def interrupt(command, **options):
            result = self.container(command, **options)
            if command[1] == "workspace-invoke" and self.calls("clean") and not interrupted:
                interrupted.append(json.loads(options["input"])["operation"])
                raise subprocess.TimeoutExpired(command, 160)
            return result

        self.run_container.side_effect = interrupt
        self.assertEqual(self.cli("-w", self.workspace), 37)
        self.assertTrue(interrupted)
        self.assertEqual(len(self.calls("clean")), 1)
        self.assertFalse((self.home / (interrupted[0] + ".reply")).exists())
        self.assert_retired(1)

    def test_new_tool_grants_require_restart_and_stay_scoped_after_join(self):
        self.share_file(".claude/settings.json")
        self.share_file(".codex/AGENTS.md")
        self.share_settings("claude: {settings: true}")
        peer = self.process("codex", "-w", self.workspace, WAIT="guest")
        marker = self.wait_for(peer, "guest")
        with self.assertRaisesRegex(SystemExit, "stale shares"):
            self.cli("claude", "-w", self.workspace)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["1\n", "n\n"], "claude")
        self.assertIn(".claude/settings.json", self.errors.getvalue())
        self.assertEqual(self.launch_with_answers(["2\n"], "claude"), 0)
        self.assertFalse(self.calls("ensure")[-1][1]["mounts"])
        self.assertFalse(self.calls("stop"))
        self.assertEqual(self.launch_with_answers(["1\n", "y\n"], "claude"), 0)
        self.assert_share_flags(self.calls("workspace-create")[-1], files=[".claude/settings.json", ".codex/AGENTS.md"])
        self.assertEqual([m["destination"] for m in self.calls("ensure")[-1][1]["mounts"]],
                         ["/home/sandbox/.claude/settings.json"])
        self.assert_boots(2)
        marker.unlink()
        self.finish(peer, 125)

    def test_bad_operation_target_cannot_direct_recovery_at_a_live_peer(self):
        self.hold_guest()
        file, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(file.stem) as state:
            original = persistent.read_project(state, file.stem)
            process, = original["processes"]
            task, = original["tasks"]
            for change in ({"operation": "release", "process": process, "container": "f" * 32},
                           {"operation": "ensure", "slot": "e" * 32, "container": task},
                           {"operation": "retire", "container": task}, {"operation": "shutdown"}):
                record = original | {"intent": {"id": "f" * 32, **change}}
                persistent.save_project(state, file.stem, record)
                with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "invalid"):
                    persistent.read_project(state, file.stem)
            persistent.save_project(state, file.stem, original)
        self.assertFalse(self.calls("stop", "delete"))

    def test_lost_lease_must_still_match_before_guest_cleanup(self):
        first, _ = self.hold_guest()
        first.kill()
        self.finish(first, -9)
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]
        lease = self.home / ".sbx/state" / "operations" / f"owner-{process}.lease"
        original = self.home / "original-proof"

        def replace(event):
            if event[0] == "status":
                lease.rename(original)
                lease.touch(mode=0o600)

        with patch.object(self.container, "before", replace):
            self.assertTrue(self.reconcile(scope))
        self.assertFalse(self.calls("clean", "stop", "delete"))
        original.replace(lease)
        self.assertFalse(self.reconcile(scope))
        self.assert_retired(1)

    def test_read_only_workspace_is_rejected_even_with_existing_settings(self):
        (self.workspace / ".sbx").mkdir()
        access = os.access

        def read_only(path, mode, *args, **kwargs):
            if path == self.workspace and mode & os.W_OK:
                return False
            return access(path, mode, *args, **kwargs)

        with patch("os.access", read_only), self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertIn("writable", self.errors.getvalue())
        self.run_container.assert_not_called()

    def test_next_entry_recovers_lost_peer_without_interrupting_live_sibling(self):
        first, _ = self.hold_guest()
        second = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other")
        marker = self.wait_for(second, "other")
        original, sibling = [request for _, request in self.calls("release")]
        first.kill()
        self.finish(first, -9)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assertEqual(self.calls("release")[-1][1]["container"], sibling["container"])
        self.assertEqual(self.calls("retire"), [["retire", {"container": original["container"]}]])
        self.assertIsNone(second.poll())
        self.assertFalse(self.calls("stop", "delete"))
        marker.unlink()
        self.finish(second, 0)
        self.assert_boots(1)

    def test_a_live_launcher_with_an_exited_guest_cannot_keep_its_environment_reusable(self):
        primary, release = self.hold_guest()
        peer = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="peer")
        marker = self.wait_for(peer, "peer")
        process = self.calls("release")[0][1]["process"]
        (self.home / process).write_text("37")
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        first, other, fresh = [request for _, request in self.calls("ensure")]
        self.assertNotEqual(first["slot"], fresh["slot"])
        self.assertEqual([fields["container"] for _, fields in self.calls("retire")],
                         [first["container"], fresh["container"]])
        self.assertNotIn(other["container"], [fields["container"] for _, fields in self.calls("clean")])
        release.unlink()
        self.finish(primary, 37)
        self.assertFalse(self.calls("shutdown", "stop"))
        marker.unlink()
        self.finish(peer, 0)
        self.assert_boots(1)

    def test_new_admission_after_interrupted_drain_requires_verified_retirement(self):
        name = self.create_idle_vm()
        self.assertFalse(self.calls("retire", "stop"))
        with self.assertRaisesRegex(SystemExit, "sbx stop"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assertEqual(self.cli("stop", name), 0)
        self.assertFalse(self.root().exists())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)
        first, second = [event for _, event in self.calls("release")]
        self.assertNotEqual(first["process"], second["process"])
        self.assertCountEqual([request["process"] for _, request in self.calls("clean")],
                              [first["process"], second["process"]])
        admitted = {first["container"], second["container"]}
        ensured = [request for _, request in self.calls("ensure")]
        self.assertEqual({request["container"] for request in ensured}, admitted)
        self.assertTrue(all(request["create"] for request in ensured))
        self.assertNotEqual(ensured[0]["slot"], ensured[1]["slot"])
        self.assertCountEqual([request["container"] for _, request in self.calls("retire")], admitted)
        for index in (0, 1):
            guest = json.loads((self.home / ("guest-" + self.sandbox(index))).read_text())
            self.assertFalse(guest["tasks"] or guest["slots"])

    def test_rejected_first_environment_enters_verified_drain_without_a_slot(self):
        def check_drain(event):
            if event[0] == "shutdown":
                project, = self.state.glob("workspaces/project-*.json")
                record = json.loads(project.read_text())
                self.assertEqual(record["phase"], "draining")
                self.assertFalse(record["slots"] or record["tasks"] or record["processes"])

        self.container.before = check_drain
        self.container.guest_error = "ensure"
        with self.assertRaisesRegex(SystemExit, "target"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("shutdown")), 1)
        self.assertFalse(self.calls("prepare", "release"))
        self.assertFalse(self.root().parent.exists())

    def test_rejected_environment_is_not_recorded_or_reopened_beside_a_live_peer(self):
        child, marker = self.hold_guest()
        with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
            self.cli("codex", "-w", self.workspace)
        record, = self.home.glob(".sbx/state/workspaces/project-*.json")
        self.assertEqual(set(json.loads(record.read_text())["slots"]), {self.calls("ensure")[0][1]["slot"]})
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        first, rejected, fresh = [request["slot"] for _, request in self.calls("ensure")]
        self.assertEqual(len({first, rejected, fresh}), 3)
        self.assertFalse(any(request.get("prepared") for _, request in self.calls("ensure")[1:]))
        self.assertEqual(len([args for args in self.calls("image") if args[1] == "save"]), 2)
        self.assertFalse(self.calls("shutdown", "stop"))
        marker.unlink()
        self.finish(child, 0)
        self.assert_boots(1)

    def test_unaccounted_writable_snapshot_blocks_recovery_even_after_mount_rejection(self):
        def leave_snapshot(args):
            if args[0] != "ensure":
                return
            database = self.home / ("guest-" + self.sandbox())
            records = json.loads(database.read_text())
            identity = args[1]["identity"]
            slot = args[1]["slot"]
            records["slots"][slot] = {"slot": slot, "identity": identity, "parent": persistent._parent(identity)}
            database.write_text(json.dumps(records))

        with (
            patch.object(self.container, "before", leave_snapshot), patch.object(self.container, "guest_error", "ensure"),
            self.assertRaisesRegex(SystemExit, "inventory"),
        ):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("prepare", "stop", "shutdown"))
        self.assertTrue(self.root().exists())

    def test_failed_ensure_leaves_a_fence_but_not_a_stranded_sibling(self):
        first, _ = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        first_process = self.calls("release")[0][1]["process"]

        def timeout(action, result):
            return {"state": "error", "error": "context deadline exceeded"} if action == "ensure" else result

        with patch.object(self.container, "mutate", timeout), self.assertRaisesRegex(SystemExit, "unresolved ensure"):
            self.cli("codex", "-w", self.workspace)
        first.kill()
        self.finish(first, -9)
        self.reconcile(scope)
        self.assertEqual([r["process"] for _, r in self.calls("clean")], [first_process])
        self.assertFalse(self.calls("shutdown", "stop", "delete"))
        with self.assertRaisesRegex(SystemExit, "unresolved ensure"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("ensure")), 2)

    def test_runtime_search_paths_are_rechecked_on_the_workload_not_the_anchor(self):
        self.grant_writable_file()
        self.build_studio(["/bin/bash", "--noprofile"])

        def change(event):
            if event[0] == "ensure":
                for tag in self.home.glob("tag-sbx-studio:*"):
                    row = json.loads(tag.read_text())
                    row["variants"][0]["config"]["config"]["Env"].append("LD_PRELOAD=/mnt/index")
                    tag.write_text(json.dumps(row))

        with patch.object(self.container, "before", change), self.assertRaisesRegex(SystemExit, "overlap"):
            self.cli("studio", "-w", self.workspace)
        self.assertFalse(self.calls("release"))
        self.assert_no_leases()
        self.assert_retired(1)

    def test_unavailable_clean_reply_stays_visible_as_unresolved(self):
        def interrupt(command, **options):
            if command[1] == "workspace-invoke":
                op = json.loads(options["input"])["operation"]
                request = json.loads((self.home / (op + ".json")).read_text())
                if request["action"] == "clean":
                    raise KeyboardInterrupt
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(), "unresolved-clean", None)
        self.assertFalse(self.calls("retire", "stop", "delete"))

    def test_host_exit_code_is_bound_to_the_verified_guest_receipt(self):
        first, marker = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]
        (self.home / process).write_text("37")
        self.assertFalse(self.reconcile(scope))
        path = self.home / ".sbx/state/operations" / f"exit-{process}.json"
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt["exit"], 37)
        path.write_text(json.dumps(receipt | {"exit": 0}))
        marker.unlink()
        _, error = first.communicate(timeout=4)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("uncertain", error)
        self.assert_retired(1)

    def test_slot_must_bind_its_image_and_config_mode_to_its_own_generation(self):
        self.enable_roots()
        self.create_idle_vm()
        file, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(file.stem) as state:
            original = persistent.read_project(state, file.stem)
            slot, = original["slots"]
            for change in ({"image": "another"}, {"use_config": False}, {"mode": "unknown"}, {"trust": "0" * 64},
                           {"base": original["slots"][slot]["generation"]}):
                record = json.loads(json.dumps(original))
                record["slots"][slot].update(change)
                persistent.save_project(state, file.stem, record)
                with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "invalid"):
                    persistent.read_project(state, file.stem)
            persistent.save_project(state, file.stem, original)
        self.assertTrue(self.root().is_file())

    def test_confirmed_terminal_loss_cleans_only_its_still_leased_process(self):
        first, marker = self.hold_guest()
        second, other = self.hold_guest("other")
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]

        def observe(state, current, proof):
            self.assertIs(ownership.check_lease(state, scope, current, proof), ownership.Ownership.LIVE)
            return ownership.Ownership.LOST if current == process else ownership.Ownership.LIVE

        self.assertTrue(self.reconcile(scope, observe))
        self.assertEqual([r["process"] for _, r in self.calls("clean")], [process])
        self.assertFalse(self.calls("retire", "stop"))
        self.assertIsNone(first.poll())
        marker.unlink()
        self.finish(first, 125)
        self.assertIsNone(second.poll())
        other.unlink()
        self.finish(second, 0)
        self.assert_boots(1)

    def test_each_boot_uses_a_new_vm_and_fresh_private_workspace(self):
        identities = {}

        def record_disk(args):
            if args[0] == "workspace-create":
                info = self.root(-1).stat()
                identities[self.sandbox(-1)] = {"device": info.st_dev, "inode": info.st_ino}
                self.root(-1).write_bytes(b"guest data")

        self.container.before = record_disk
        for flags in ((), ("--no-config",)):
            with self.subTest(flags=flags):
                for args in ((), ("ubuntu",)):
                    self.assertEqual(self.cli(*flags, *args, "-w", self.workspace), 0)
                    self.assertFalse(list(self.home.glob("vm-*")))
                    self.assertFalse(self.root(-1).parent.exists())
                    self.assertRegex(self.sandbox(-1), r"^sbx-p-[0-9a-f]{32}$")
                first, second = [args[1] for args in self.calls("workspace-create", "create")[-2:]]
                self.assertNotEqual(first["run"]["id"], second["run"]["id"])
                self.assertNotEqual(first["run"]["token"], second["run"]["token"])
                for request in (first, second):
                    self.assertEqual(request["disk"], identities[request["sandbox"]])
                    self.assertEqual(request["generation"], self.calls("workspace-provision")[-1][1]["generation"])
                    run = request["run"]["id"]
                    self.assertRegex(run, r"^sbx-r-[0-9a-f]{32}$")
                    self.assertIn((run, ["/bin/bash"]), self.container.guest_commands)
                    self.assertIn(["network", "/fake/container", run], self.calls("network"))
                    self.assertIn(["stop", run], self.calls("stop"))
                    self.assertIn(["delete", run], self.calls("delete"))
                self.assert_no_leases()
        self.assertEqual(len(identities), 4)
        self.assertEqual(len(self.calls("workspace-provision")), 4)
        self.assertEqual(len({request["slot"] for _, request in self.calls("ensure")}), 4)
        self.assertEqual([request["create"] for _, request in self.calls("ensure")], [True] * 4)

    def leave_detached_workspace(self):
        with patch.object(persistent, "reclaim", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        return self.sandbox(-1)

    def test_only_confirmed_idle_private_disk_can_be_removed(self):
        self.create_idle_vm()
        name = self.sandbox()
        path = self.root()
        old = path.with_suffix(".saved")
        path.rename(old)
        path.touch(mode=0o600)
        for args in (("-w", self.workspace), ("stop", name)):
            with self.assertRaisesRegex(SystemExit, "disk"):
                self.cli(*args)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 1)
        self.assert_inventory_row(name, "unknown", None)
        self.assertTrue(path.exists())
        old.replace(path)
        self.confirm("stop", "-f", name, answer="", rejection="cancelled")
        self.assertTrue(path.exists())
        self.confirm("stop", "-f", name)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())
        self.assertEqual(len(self.calls("workspace-provision", "workspace-create", "create", "delete")), 3)

    def test_orphaned_disk_is_not_superseded_after_losing_the_project_record(self):
        self.create_idle_vm()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        project.unlink()
        with self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        self.assertTrue(self.root().exists())

    def test_unindexed_runtime_disk_blocks_reservation_and_batch_operations(self):
        self.create_idle_vm()
        name = self.sandbox()
        project, = self.state.glob("workspaces/project-*.json")
        project.unlink()
        (self.state / "workspaces" / f"{name}.json").unlink()
        with persistent.state_lock("startup") as state:
            with self.subTest(action="reserve"), self.assertRaisesRegex(SystemExit, "ownership"):
                persistent.reject_orphan(state, project.stem)
        for args in (("-w", self.workspace), ("stop", "--all")):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "ownership"):
                self.cli(*args)
        self.assertEqual(self.cli("ls", "--format", "json"), 1)
        self.assertIn(name, self.errors.getvalue())
        self.assertEqual(json.loads(self.output.getvalue()), [])
        self.assertTrue(self.root().is_file())
        self.assertEqual(len(self.calls("workspace-provision")), 1)

    def disk_lock(self):
        root = self.root()
        info = root.stat()
        return self.state / "locks" / f"disk-{info.st_dev}-{info.st_ino}.lock"

    def test_disk_lock_excludes_competitors_without_locking_out_the_vm(self):
        phases = []

        def contend(args):
            if args[0] in ("workspace-create", "start", "stop", "delete"):
                with self.root().open() as vm:
                    try:
                        fcntl.flock(vm, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        self.fail("the VM cannot exclusively open the backing disk")
                self.assertTrue(self.disk_lock().is_file())
                with self.disk_lock().open() as competitor:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    phases.append(args[0])

        self.container.before = contend
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(phases, ["workspace-create", "start", "stop", "delete"])

    def test_disk_lock_and_foreign_attachment_exclude_launch_and_removal(self):
        name = self.leave_detached_workspace()
        path = self.root()
        before = self.calls("workspace-create", "create", "start", "stop", "delete")
        with self.disk_lock().open() as other:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            for args in (("-w", self.workspace), ("stop", name)):
                with self.assertRaisesRegex(SystemExit, "disk"):
                    self.cli(*args)
        foreign = self.home / "vm-other"
        foreign.write_text(json.dumps({"id": "other", "configuration": {"labels": {}},
                                       "disk": {"device": path.stat().st_dev, "inode": path.stat().st_ino}}))
        for args in (("-w", self.workspace), ("stop", name)):
            with self.assertRaisesRegex(SystemExit, "detached"):
                self.cli(*args)
        self.assertTrue(path.exists())
        self.assertEqual(self.calls("workspace-create", "create", "start", "stop", "delete"), before)

    def test_fresh_workspace_checks_each_mount_without_reusing_history(self):
        source = self.configure_share_file()
        proof = self.container.mountinfo
        self.container.mountinfo = MOUNTINFO
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertFalse(self.root().exists())
        config = self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
        self.container.mountinfo = proof
        self.container.guest_error = "ensure"
        with self.assertRaisesRegex(SystemExit, "target"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assert_retired(2)
        self.container.guest_error = None
        self.assertEqual(self.cli("-w", self.workspace), 0)
        config.write_text("share: []")
        with self.assertRaisesRegex(SystemExit, "unexpected host mount"):
            self.cli("-w", self.workspace)
        self.container.mountinfo = MOUNTINFO
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("workspace-create", "create")[-1][1]["mounts"], [])
        self.container.mountinfo = proof.replace(b"index ro", b"index rw")
        config.write_text("share: [{source: ~/index, target: /mnt/index, writable: true}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("workspace-create", "create")[-1][1]["mounts"], [
            {"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": True},
        ])
        self.assertFalse(self.root(-1).exists())
        self.assertEqual(len(self.calls("workspace-provision")), 6)
        self.assertEqual([request["previous"] for _, request in self.calls("ensure")], [{}] * 5)
        self.assertFalse(self.calls("export"))

    def test_replaced_directory_requires_approval_only_until_verified(self):
        source = self.home / "data"
        source.mkdir()
        self.share_settings("share: [{source: ~/data, target: /datasets}]")
        self.container.set_image_layers(archive([]), archive([]))
        self.container.mountinfo += b"52 47 0:30 /share /datasets ro - virtiofs virtiofs rw\n"
        self.container.mount_modes["/datasets"] = b"41ed"
        self.assertEqual(self.cli("-w", self.workspace), 0)
        source.rename(self.home / "old")
        source.mkdir()
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("-w", self.workspace)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"], is_first_start=True)
        self.assert_share_prompt(self.errors.getvalue(), "~/data", source, "/datasets", "directory", "read-only",
                                 replaced=True)
        self.assertEqual(self.launch_with_answers(["y\n"], is_first_start=True), 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("start")), 3)
        self.assertEqual(len(self.calls("workspace-provision")), 3)

    def test_interrupted_vm_mutation_recovers_only_after_observed_effect(self):
        for action in ("create", "start", "stop", "delete"):
            with self.subTest(action=action):
                workspace = self.home / action
                workspace.mkdir()
                pending = []

                def interrupt(command, **options):
                    if command[1] == ("workspace-create" if action == "create" else action):
                        pending.append((command, options))
                        raise KeyboardInterrupt
                    return self.container(command, **options)

                with patch("subprocess.run", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                    self.cli("-w", workspace)
                name = self.sandbox(-1)
                root = self.root(-1)
                for args in (("stop", "--force", name), ("-w", workspace)):
                    with self.assertRaisesRegex(SystemExit, "unresolved"):
                        self.cli(*args)
                (command, options), = pending
                self.assertEqual(self.container(command, **options).returncode, 0)
                self.confirm("stop", "--force", name, answer="", rejection="cancelled")
                self.confirm("stop", "--force", name)
                self.assert_no_leases()
                self.assertFalse(list(self.home.glob("vm-*")))
                self.assertFalse(root.exists())
                self.assertEqual(self.cli("-w", workspace), 0)
                self.assertNotEqual(root, self.root(-1))
                self.assertFalse(self.root(-1).exists())

    def test_prepared_source_changed_before_provision_clears_only_unsubmitted_reservation(self):
        def damage_source(event):
            if event[0] == "workspace-images":
                manifest, = self.home.glob(".sbx/cache/prepared/builtin/*/manifest.json")
                manifest.rename(manifest.with_suffix(".missing"))

        with patch.object(self.container, "before", damage_source), self.assertRaisesRegex(SystemExit, "incomplete"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-provision", "workspace-create"))
        self.assertFalse(list(self.state.glob("workspaces/project-*.json")))
        index, = self.state.glob("workspaces/sbx-p-*.json")
        self.assertTrue(json.loads(index.read_bytes())["removed"])
        missing, = self.home.glob(".sbx/cache/prepared/builtin/*/manifest.missing")
        missing.rename(missing.with_suffix(".json"))
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertNotEqual(self.sandbox(), index.stem)

    def test_post_provision_clone_verification_failure_keeps_reservation_and_disk(self):
        def damage_clone(command, **options):
            result = self.container(command, **options)
            if command[1] == "workspace-provision" and json.loads(options["input"])["sandbox"].startswith("sbx-p-"):
                with self.root().open("r+b") as disk:
                    disk.write(b"damaged")
            return result

        with patch("subprocess.run", side_effect=damage_clone), self.assertRaisesRegex(SystemExit, "clone"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-create"))
        self.assertTrue(self.root().exists())
        with self.assertRaisesRegex(SystemExit, "unresolved provision"):
            self.cli("-w", self.workspace)

    def test_rejected_provision_cannot_infer_absence_from_a_replaced_private_root(self):
        saved = self.home / "saved"

        def fail(command, **options):
            result = self.container(command, **options)
            if command[1] != "workspace-provision" or json.loads(options["input"])["sandbox"].startswith("sbx-s-"):
                return result
            (self.home / ".sbx").rename(saved)
            (self.home / ".sbx").mkdir(mode=0o700)
            return subprocess.CompletedProcess(command, 1, b"", b"")

        with patch("subprocess.run", side_effect=fail), self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertTrue((saved / "runtime" / self.sandbox() / "disk.ext4").is_file())
        project, = saved.glob("state/workspaces/project-*.json")
        self.assertEqual(json.loads(project.read_text())["intent"]["operation"], "provision")

    def test_retry_only_after_synchronous_provision_rejection_without_a_disk(self):
        for returncode, leftover in ((1, False), (1, True), (-9, False)):
            workspace = self.home / f"case-{returncode}-{leftover}"
            workspace.mkdir()

            def fail(command, **options):
                if command[1] != "workspace-provision" or json.loads(options["input"])["sandbox"].startswith("sbx-s-"):
                    return self.container(command, **options)
                if leftover:
                    self.container(command, **options)
                return subprocess.CompletedProcess(command, returncode, b"", b"private-marker")

            with self.subTest(returncode=returncode, leftover=leftover):
                with patch("subprocess.run", side_effect=fail), self.assertRaisesRegex(SystemExit, "provision"):
                    self.cli("-w", workspace)
                if returncode == 1 and not leftover:
                    self.assertEqual(self.cli("-w", workspace), 0)
                else:
                    with self.assertRaisesRegex(SystemExit, "unresolved provision"):
                        self.cli("-w", workspace)
                    if leftover:
                        self.assertTrue(self.root(-1).exists())
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)

    def sandbox_boots(self):
        return [request["sandbox"] for _, request in self.calls("workspace-create", "create")]

    def assert_retired(self, count):
        runs = [run for _, run in self.calls("start")[:count]]
        self.assertEqual(len(runs), count)
        self.assertEqual(self.calls("stop", "delete"), [[action, run] for run in runs for action in ("stop", "delete")])

    def assert_boots(self, count, *, retired=None):
        self.assertEqual(self.sandbox_boots(), [self.sandbox(index) for index in range(count)])
        self.assertEqual(len(set(self.sandbox_boots())), count)
        runs = [request["run"]["id"] for _, request in self.calls("workspace-create", "create")]
        self.assertEqual(len(set(runs)), count)
        self.assertEqual(self.calls("start"), [["start", run] for run in runs])
        self.assert_retired(count if retired is None else retired)

    def test_live_runner_verifies_ownership_and_distinguishes_idle_disk_from_run(self):
        from integration_network import NetworkIntegrationTests

        self.share_settings("trust_host_cas: false")
        child, release = self.hold_guest()
        runner = NetworkIntegrationTests()
        runner.container = Path("/fake/container")
        runner.home, runner.workspace = self.home, self.workspace
        runner.state = self.home / ".sbx/state"
        runner.before = {"unrelated"}
        runner.disk = None
        runner.expected_shares = {}
        runner.generation = self.calls("workspace-provision")[0][1]["generation"]
        run = self.calls("start")[0][1]
        self.assertEqual(runner.target(), ("running", 1, run))
        runner.before.add(run)
        with self.assertRaises(AssertionError):
            runner.target()
        runner.before.remove(run)
        self.assertEqual(runner.disk, self.sandbox())
        self.root().rename(self.home / "original")
        self.root().touch(mode=0o600)
        with self.assertRaises((AssertionError, SystemExit)):
            runner.target()
        (self.home / "original").replace(self.root())
        release.unlink()
        self.finish(child, 0)
        self.assertIsNone(runner.target())
        child, release = self.hold_guest("replacement")
        retired = self.state / "workspaces" / f"{runner.disk}.json"
        saved = json.loads(retired.read_text())
        retired.write_text(json.dumps(saved | {"removed": False}))
        with self.assertRaises(AssertionError):
            runner.target()
        retired.write_text(json.dumps(saved))
        self.assertEqual(runner.target(), ("running", 1, self.calls("start")[-1][1]))
        self.assertEqual(runner.disk, self.sandbox(-1))
        release.unlink()
        self.finish(child, 0)

    def test_interrupted_reclamation_only_finishes_with_verified_stop(self):
        for after in (False, True):
            with self.subTest(after=after):
                name = self.create_idle_vm()
                root = self.root(-1)
                unlink = os.unlink

                def interrupt(path, **options):
                    if path != root.name:
                        return unlink(path, **options)
                    if after:
                        unlink(path, **options)
                    raise KeyboardInterrupt

                with patch("os.unlink", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
                    self.cli("stop", name)
                self.assertEqual(root.exists(), not after)
                with self.assertRaisesRegex(SystemExit, "unresolved remove"):
                    self.cli("-w", self.workspace)
                self.assertEqual(self.cli("stop", name), 0)
                self.assertFalse(root.exists())
                self.assertFalse(root.parent.exists())
                self.assertEqual(self.cli("ls"), 0)
                self.assertFalse(self.output.getvalue())

    def test_runtime_disk_removal_preserves_an_unexpected_directory_entry(self):
        name = self.leave_detached_workspace()
        extra = self.root().with_name("unowned")
        extra.write_bytes(b"keep")
        answer = io.StringIO(name + "\n")
        answer.isatty = lambda: True
        with patch("sys.stdin", answer), self.assertRaises(SystemExit):
            self.cli("stop", name)
        self.assertEqual(extra.read_bytes(), b"keep")
        self.assertTrue(self.root().is_file())

    def test_runtime_disk_sync_failure_keeps_removal_recoverable(self):
        for target in ("disk directory", "runtime"):
            with self.subTest(target=target):
                name = self.leave_detached_workspace()
                path = self.root(-1)
                directory = (path.parent if target == "disk directory" else path.parent.parent).stat()
                sync = os.fsync

                def fail_sync(fd):
                    if os.path.samestat(os.fstat(fd), directory):
                        raise OSError("disk sync failed")
                    sync(fd)

                answer = io.StringIO(name + "\n")
                answer.isatty = lambda: True
                with patch("os.fsync", side_effect=fail_sync), patch("sys.stdin", answer):
                    with self.assertRaisesRegex(SystemExit, "disk sync failed"):
                        self.cli("stop", name)
                self.assertFalse(path.exists())
                self.assertEqual(path.parent.exists(), target == "disk directory")
                with self.assertRaisesRegex(SystemExit, "unresolved remove"):
                    self.cli("-w", self.workspace)
                self.assertEqual(self.cli("stop", name), 0)
                self.assertFalse(path.parent.exists())

    def test_removal_rechecks_short_id_after_final_detachment_proof(self):
        name = self.leave_detached_workspace()
        short = name[6:18]
        disk = self.root()
        project, = self.state.glob("workspaces/project-*.json")
        collision = name[:-1] + ("1" if name.endswith("0") else "0")

        def compete(args):
            if args[0] == "list" and json.loads(project.read_text())["intent"]:
                (self.state / "workspaces" / f"{collision}.json").touch(mode=0o600, exist_ok=False)

        self.container.before = compete
        answer = io.StringIO(short + "\n")
        answer.isatty = lambda: True
        with patch("sys.stdin", answer), self.assertRaisesRegex(SystemExit, "ambiguous"):
            self.cli("stop", short)
        self.assertTrue(disk.exists())

    def test_runtime_disk_removal_cannot_overwrite_a_changed_record(self):
        name = self.leave_detached_workspace()
        project, = self.state.glob("workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            record = persistent.read_project(state, project.stem)
            with persistent.lock_disk(state, record) as fd:
                persistent.begin(state, project.stem, record.copy(), "remove")
                latest = project.read_bytes()
                with self.assertRaisesRegex(SystemExit, "changed"):
                    persistent.remove_runtime_disk(Path("/fake/container"), state, project.stem, record, fd, requested=name)
                self.assertEqual(project.read_bytes(), latest)
                self.assertTrue(self.root().is_file())

    def test_runtime_disk_removal_rechecks_locked_state_after_detachment(self):
        name = self.leave_detached_workspace()
        project, = self.state.glob("workspaces/project-*.json")

        def replace_state(args):
            if args[0] == "list" and json.loads(project.read_text())["intent"]:
                self.state.rename(self.home / "saved")
                self.state.mkdir(mode=0o700)

        self.container.before = replace_state
        answer = io.StringIO(name + "\n")
        answer.isatty = lambda: True
        with patch("sys.stdin", answer), self.assertRaisesRegex(SystemExit, "state"):
            self.cli("stop", name)
        self.assertTrue(self.root().is_file())

    def test_removal_rechecks_directory_entry_after_final_detachment_proof(self):
        name = self.leave_detached_workspace()
        disk = self.root()
        project, = self.state.glob("workspaces/project-*.json")

        def substitute(args):
            if args[0] == "list" and json.loads(project.read_text())["intent"]:
                disk.rename(self.home / "saved")
                disk.write_bytes(b"other data")
                disk.chmod(0o600)

        self.container.before = substitute
        answer = io.StringIO(name + "\n")
        answer.isatty = lambda: True
        with patch("sys.stdin", answer), self.assertRaisesRegex(SystemExit, "disk"):
            self.cli("stop", name)
        self.assertEqual(disk.read_bytes(), b"other data")
        self.assertTrue((self.home / "saved").is_file())

    def assert_stale_listing(self):
        self.assertEqual(self.cli("ls", "--format", "json"), 1)
        row, = json.loads(self.output.getvalue())
        self.assertEqual((row["id"], row["state"], row["processes"]), (self.sandbox(), "stale", None))
        self.assertIn(f"sbx stop -f {self.sandbox()[6:18]}", self.errors.getvalue())
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 1)
        self.assert_inventory_row(self.sandbox(), "stale", None)

    def test_recorded_run_that_disappears_cannot_reopen_until_recovered(self):
        child, _ = self.hold_guest()
        child.kill()
        self.finish(child, -9)
        self.disconnect_gateway(self.calls("start")[0][1])
        self.disk().unlink()
        self.assert_stale_listing()
        with self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("stop", "delete"))
        self.assert_stale_cleanup("absent")
        self.assertFalse(self.root().exists())

    def test_stopped_vm_cleanup_reclaims_disk_and_clears_only_after_consent(self):
        self.lose_owner(self.workspace)
        self.disconnect_gateway(self.calls("start")[0][1])
        row = json.loads(self.disk().read_text())
        row["status"]["state"] = "stopped"
        self.disk().write_text(json.dumps(row))
        # A powered-off guest retains its slots but has no in-memory tasks or processes.
        guest = self.home / ("guest-" + self.sandbox())
        guest.write_text(json.dumps({**json.loads(guest.read_text()), "tasks": {}, "processes": {}}))
        self.assert_stale_listing()
        self.assert_stale_cleanup("stopped")
        self.assertFalse(self.calls("stop"))
        self.assertEqual(len(self.calls("delete")), 1)
        self.assertFalse(self.root().exists())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        first, second = self.calls("start")
        self.assertNotEqual(first, second)
        self.assertEqual(self.sandbox_boots(), [self.sandbox(), self.sandbox(1)])
        self.assertEqual(self.calls("stop", "delete"), [
            ["delete", first[1]], ["stop", second[1]], ["delete", second[1]],
        ])

    def assert_stale_cleanup(self, state):
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        before = project.read_bytes()
        name = self.sandbox()
        with self.assertRaisesRegex(SystemExit, f"sbx stop --force {name}"):
            self.cli("stop", name)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop(name, "\n")
        preview = Text.from_ansi(self.errors.getvalue()).plain
        for detail in (name, self.workspace.name, state, "Recorded Processes: 1", "discard",
                       "Clear stale", "[y/N]"):
            self.assertIn(detail, preview)
        self.assertNotRegex(preview, "kill|will end|Stop the entire")
        self.assertEqual(project.read_bytes(), before)
        self.assertFalse(self.calls("clean", "stop", "delete"))
        self.assertEqual(self.force_stop(name, "yes\n"), 0)
        self.assert_no_leases()

    def test_missing_project_and_disk_do_not_release_a_reserved_sandbox(self):
        self.create_idle_vm()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        self.root().rename(self.home / "moved")
        project.unlink()
        with self.assertRaisesRegex(SystemExit, "ownership"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("workspace-provision")), 1)

    def test_verified_run_must_keep_its_ownership_index_through_final_stop_inspection(self):
        name = self.create_idle_vm()
        index = self.home / ".sbx/state/workspaces" / (name + ".json")
        inspections = 0

        def replace_index(args):
            nonlocal inspections
            if args[0] == "inspect":
                inspections += 1
                if inspections == 2:
                    index.write_text("{}")

        self.container.before = replace_index
        with self.assertRaisesRegex(SystemExit, "ownership"):
            self.cli("stop", name)
        self.assertFalse(self.calls("stop", "delete"))

    def test_reaper_defers_observation_during_disk_contention(self):
        child, marker = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        key, _ = persistent.project_identity(self.workspace)
        observe = Mock(return_value=ownership.Ownership.LIVE)
        before = (self.home / "calls").read_bytes()
        with self.disk_lock().open() as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(self.reconcile(scope, observe))
            observe.assert_not_called()
            self.assertEqual((self.home / "calls").read_bytes(), before)
            with persistent.state_lock(key, wait=False) as state:
                persistent.require_live(state, persistent.read_project(state, key))
        self.assertTrue(self.reconcile(scope, observe))
        observe.assert_called_once()
        self.assertTrue(self.calls("status"))
        marker.unlink()
        self.finish(child, 0)
        self.assert_retired(1)

    def test_reaper_does_not_treat_open_failure_as_disk_contention(self):
        self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        lock = self.disk_lock().name
        original = os.open

        def fail_open(path, *args, **kwargs):
            if path == lock:
                raise BlockingIOError(errno.EAGAIN, "cannot open disk lock")
            return original(path, *args, **kwargs)

        with patch("os.open", fail_open), self.assertRaisesRegex(SystemExit, "cannot open disk lock"):
            self.reconcile(scope)

    def test_receipt_probe_cannot_bypass_disk_exclusion_during_disk_contention(self):
        key, _ = persistent.project_identity(self.workspace)
        polls = []

        def contend():
            held = self.enterContext(self.disk_lock().open())
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def wait(delay):
                self.assertGreater(delay, 0)
                self.assertFalse(self.calls("status"))
                self.assertFalse(self.calls("stop", "delete"))
                with persistent.state_lock(key, wait=False) as state:
                    persistent.require_live(state, persistent.read_project(state, key))
                polls.append(delay)
                if len(polls) == 2:
                    held.close()
                    clock.sleep.side_effect = time.sleep

            clock.sleep.side_effect = wait

        self.container.after_guest = contend
        self.container.status = 37
        with patch.object(persistent, "time", wraps=time) as clock:
            self.assertEqual(self.cli("-w", self.workspace), 37)
        self.assertTrue(polls)
        self.assertIn("disk", self.errors.getvalue())
        self.assertIn(f"sbx ls {self.sandbox()}", self.errors.getvalue())
        self.assert_retired(1)
        self.assert_no_leases()

    def test_application_cannot_remove_an_unknown_disk_layout(self):
        self.create_idle_vm()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            original = persistent.read_project(state, project.stem)
        for invalid in ({"format": "unknown"}, {"disk": {**original["disk"], "path": "foreign"}},
                        {"instance": {**original["instance"], "generation": {}}},
                        {"instance": {**original["instance"], "shares": {}}}):
            with self.subTest(invalid=invalid), persistent.state_lock(project.stem) as state:
                persistent.save_project(state, project.stem, original | invalid)
            for args in (("-w", self.workspace), ("stop", self.sandbox())):
                with self.assertRaisesRegex(SystemExit, "unsupported"):
                    self.cli(*args)
            self.assertTrue(self.root().exists())
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)

    def test_history_directory_is_not_created_on_declined_port_request_with_prior_shares(self):
        self.share_file(".ssh/known_hosts")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.write_project_config("claude: {sessions: true}\nnetwork: {reverse: [9000]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"], "claude")
        self.assertFalse((self.home / ".claude/projects").exists())
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)

    def test_missing_helper_at_provision_does_not_leave_a_pending_sandbox(self):
        def lookup(tool):
            if tool == "sbx-runtime" and list(self.state.glob("workspaces/project-*.json")):
                return None
            return f"/fake/{tool}"

        with patch("shutil.which", side_effect=lookup), self.assertRaisesRegex(SystemExit, "sbx-runtime"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-provision", "workspace-create", "create"))
        self.assertEqual(self.cli("-w", self.workspace), 0)

    def test_recovery_can_finish_after_verified_clean_and_interrupted_lease_cleanup(self):
        child, _ = self.hold_guest()
        child.kill()
        self.finish(child, -9)
        name = self.sandbox()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        nonce, = json.loads(project.read_text())["processes"]
        unlink = os.unlink

        def interrupt(path, **options):
            unlink(path, **options)
            if path == f"owner-{nonce}.lease":
                raise KeyboardInterrupt

        answer = io.StringIO("y\n")
        answer.isatty = lambda: True
        with (
            patch("os.unlink", side_effect=interrupt), patch("sys.stdin", answer), self.assertRaises(KeyboardInterrupt),
        ):
            self.cli("stop", "--force", name, is_terminal=True)
        self.assertFalse((self.state / "operations" / f"owner-{nonce}.lease").exists())
        self.assertEqual(len(self.calls("clean")), 1)
        self.confirm("stop", "--force", name)
        self.assert_no_leases()
        self.assertFalse(project.exists())
        self.assertFalse(self.root().exists())
        self.assert_retired(1)

    def test_unverifiable_run_approvals_and_intent_never_authorize_access(self):
        self.hold_guest()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            original = persistent.read_project(state, project.stem)
        for damaged in ({"share_approvals": []}, {"intent": {"operation": None, "id": "0" * 32}},
                        {"images": []}, {"images": [{"index": "latest"}]}):
            with self.subTest(field=next(iter(damaged))):
                with persistent.state_lock(project.stem) as state:
                    persistent.save_project(state, project.stem, original | damaged)
                with self.assertRaisesRegex(SystemExit, "invalid"):
                    self.cli("-w", self.workspace)
                self.assertEqual(self.cli("ls"), 1)
        self.assertFalse(self.calls("stop", "delete"))
        self.assert_single_guest()

    def assert_single_guest(self):
        probe, guest = self.calls("exec")
        self.assertEqual(probe[-1], "/proc/self/mountinfo")
        self.assertEqual(guest[1], "-it")
        return guest

    def cli(self, *args, is_terminal=False):
        self.output = io.StringIO()
        self.errors = io.StringIO()
        with (
            patch("sys.argv", ["sbx", *map(str, args)]), patch("subprocess.Popen", self.container.client),
            patch.object(self.output, "isatty", return_value=is_terminal),
            patch.object(self.errors, "isatty", return_value=is_terminal),
            redirect_stdout(self.output), redirect_stderr(self.errors),
        ):
            return sbx.main()

    def test_ps_empty_and_invalid_requests_do_not_prepare_container(self):
        self.assertEqual(self.cli("ps"), 0)
        self.assertEqual(self.output.getvalue(), "")
        self.assertEqual(self.cli("ps", "--format", "json"), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [])
        for args in [(".",), ("--running",), ("-q", "--format", "json"), ("--im", "ubuntu")]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.cli("ps", *args)
            self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()

    def test_ps_lists_verified_processes_and_filters_without_inspecting_unrelated_workspaces(self):
        started = int(time.time())
        self.hold_guest()
        second = self.process("codex", "-w", self.workspace, "--", "private-argument", WAIT="guest", NAME="other")
        self.wait_for(second, "other")
        name = self.sandbox()
        ubuntu, codex = [request["process"] for _, request in self.calls("release")]
        common = {"id": name, "trust": "host", "state": "running", "tty": None, "workspace": str(self.workspace)}
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        environments = {item["image"]: item["id"] for item in json.loads(self.output.getvalue())["environments"]}
        self.assertNotEqual(environments["ubuntu"], environments["codex"])
        rows = [
            {**common, "image": image, "process_id": process, "environment_id": environments[image], "command": command}
            for image, process, command in (("ubuntu", ubuntu, "bash"), ("codex", codex, "codex"))
        ]

        def checked_rows():
            self.assertNotIn("private-argument", self.output.getvalue())
            result = json.loads(self.output.getvalue())
            for row in result:
                self.assertIn(row.pop("uptime_seconds"), range(int(time.time()) - started + 1))
            return result

        self.assertEqual(self.cli("ps", "--format", "json"), 0)
        self.assertCountEqual(checked_rows(), rows)
        other = self.home / "another"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm()
        self.root(1).unlink()
        for target in (name, name[6:18]):
            self.assertEqual(self.cli("ps", target, "--image", "codex", "--format", "json"), 0)
            self.assertEqual(checked_rows(), rows[1:])
        with patch("subprocess.run", side_effect=AssertionError("no matching Image")):
            self.assertEqual(self.cli("ps", "--image", "code", "--format", "json"), 0)
            self.assertEqual(json.loads(self.output.getvalue()), [])

    def test_shell_and_agent_keep_their_own_commands_through_launcher_loss(self):
        self.share_file(".codex/AGENTS.md")
        self.share_settings("env: [MODE=wrapped]")
        shell = self.process("shell", "codex", "-w", self.workspace, "--", "-c", "private-argument", WAIT="guest")
        self.wait_for(shell, "guest")
        agent = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="agent")
        marker = self.wait_for(agent, "agent")
        environment, = [request for _, request in self.calls("ensure")]
        self.assertEqual(environment["identity"]["command"], ["codex"])
        self.assertEqual([m["destination"] for m in environment["mounts"]], ["/home/sandbox/.codex/AGENTS.md"])
        bash_id, agent_id = [request["process"] for _, request in self.calls("release")]
        for state in ("running", "lost"):
            if state == "lost":
                shell.kill()
                self.finish(shell, -9)
            self.assertEqual(self.cli("ps", "--image", "codex", "--format", "json"), 0)
            self.assertNotIn("private-argument", self.output.getvalue())
            rows = json.loads(self.output.getvalue())
            self.assertEqual({row["environment_id"] for row in rows}, {environment["slot"]})
            self.assertCountEqual([(r["process_id"], r["command"], r["state"]) for r in rows],
                                  [(bash_id, "bash", state), (agent_id, "codex", "running")])
        records = list(self.state.rglob("*.json"))
        self.assertTrue(records)
        for record in records:
            self.assertNotIn("private-argument", record.read_text())
        self.assertEqual(self.cli("shell", "codex", "-w", self.workspace), 0)
        self.assertEqual(len(self.calls("ensure")), 1)
        self.assertFalse(self.calls("retire", "stop"))
        marker.unlink()
        self.finish(agent, 0)
        self.assertEqual(len(self.calls("retire")), 1)

    def test_ps_warns_for_selected_runs_without_assuming_guest_status(self):
        self.assertEqual(self.cli("--version"), 0)
        installed = self.output.getvalue().split()[1]
        self.hold_guest()
        short = self.sandbox()[6:18]
        process = self.calls("release")[0][1]["process"]
        different = "10.20.30" if installed != "10.20.30" else "11.0.0"
        for version in (different, None):
            project = self.set_run_version(version)
            before = project.read_bytes()
            self.assertEqual(self.cli("ps", "--image", "codex"), 0)
            self.assertEqual(self.errors.getvalue(), "")
            self.assertEqual(self.cli("ps", "--image", "ubuntu", "-q"), 0)
            self.assertEqual(self.output.getvalue().splitlines(), [process[:12]])
            for value in (short, installed, version or "unknown"):
                self.assertIn(value, self.errors.getvalue())
            self.assertEqual(self.cli("ps", short), 0)
            header, row = self.output.getvalue().splitlines()
            self.assertNotIn("VERSION", header.split())
            self.assertIn("running", row.split())
            with patch.object(self.container, "mutate", lambda action, data: {} if action == "inventory" else data):
                self.assertEqual(self.cli("ps", short, "--format", "json"), 1)
            row, = json.loads(self.output.getvalue())
            self.assertEqual(row["state"], "unknown")
            self.assertIn(installed, self.errors.getvalue())
            self.assertEqual(project.read_bytes(), before)
        self.assertFalse(self.calls("clean", "retire", "stop", "delete"))

    def test_ps_reports_lost_launcher_even_after_vm_stops(self):
        self.lose_owner(self.workspace)
        process = self.calls("release")[0][1]["process"]
        for state, expected in (("running", 0), ("stopped", 1)):
            vm = json.loads(self.disk().read_text())
            vm["status"]["state"] = state
            self.disk().write_text(json.dumps(vm))
            self.assertEqual(self.cli("ps", "--format", "json"), expected)
            row, = json.loads(self.output.getvalue())
            self.assertEqual((row["process_id"], row["state"]), (process, "lost"))
        self.assertFalse(self.calls("clean", "retire", "stop", "delete"))

    def test_ps_retains_uncertain_process_without_hiding_verified_peer(self):
        self.hold_guest()
        second = self.process("-w", self.workspace, WAIT="guest", NAME="other")
        self.wait_for(second, "other")

        affected, peer = [request["process"] for _, request in self.calls("release")]
        self.assertNotEqual(affected, peer)

        def assert_states(peer_state):
            rows = json.loads(self.output.getvalue())
            self.assertCountEqual([(row["process_id"], row["state"]) for row in rows],
                                  [(affected, "unknown"), (peer, peer_state)])

        for reply in ({"state": "exited", "exit": 0}, {}):
            def uncertain_status(action, data):
                if action == "status" and self.calls("status")[-1][1]["process"] == affected:
                    return reply
                return data

            with self.subTest(reply=reply), patch.object(self.container, "mutate", uncertain_status):
                result = self.cli("ps", "--format", "json")
                if not reply:
                    self.assertEqual(result, 1)
                assert_states("running")
        with patch.object(self.container, "mutate", lambda action, data: {} if action == "inventory" else data):
            self.assertEqual(self.cli("ps", "--format", "json"), 1)
            assert_states("unknown")
        (self.home / f".sbx/state/operations/owner-{affected}.lease").unlink()
        self.assertEqual(self.cli("ps", "--format", "json"), 1)
        assert_states("running")
        self.assertNotIn(".lease", self.errors.getvalue() + self.output.getvalue())

    def guard_device_open(self, original):
        def guard(*args, **kwargs):
            path = args[0] if args else kwargs.get("file", kwargs.get("path"))
            if not isinstance(path, int) and os.fsdecode(path).startswith("/dev/"):
                self.fail("opened a device during inventory")
            return original(*args, **kwargs)

        return guard

    def test_ps_terminal_lookup_matches_both_device_layouts_without_opening_nodes(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        info = os.fstat(slave)
        identity = f"{info.st_dev}:{info.st_ino}:{info.st_rdev}"
        unmatched = f"{info.st_dev}:{info.st_ino + 1}:{info.st_rdev}"
        for directory, name in (("/dev", "ttys042"), ("/dev/pts", "42")):
            path = os.path.join(directory, name)
            device = MagicMock(path=path)
            device.__fspath__.return_value = path
            device.name = name

            def scan(root):
                return nullcontext([device] if str(root) == directory else [])

            def metadata(node, *, follow_symlinks=True):
                if os.fspath(node) != path:
                    raise FileNotFoundError(node)
                return info if follow_symlinks or not is_link else link

            link = Mock(st_mode=stat.S_IFLNK, st_dev=info.st_dev, st_ino=info.st_ino + 2, st_rdev=0)
            device.stat.side_effect = lambda **options: metadata(path, **options)
            with (self.subTest(directory=directory), patch("os.scandir", scan),
                  patch("os.listdir", lambda root: [name] if str(root) == directory else []),
                  patch("os.stat", metadata), patch("os.lstat", lambda node: metadata(node, follow_symlinks=False)),
                  patch("os.open", self.guard_device_open(os.open)),
                  patch("builtins.open", self.guard_device_open(open)),
                  patch("io.open", self.guard_device_open(io.open))):
                is_link = False
                device.is_symlink.return_value = False
                self.assertEqual(ownership.terminal_name(identity), name)
                self.assertEqual(ownership.terminal_name(unmatched), "?")
                is_link = True
                device.is_symlink.return_value = True
                self.assertEqual(ownership.terminal_name(identity), "?")

    def test_ps_matches_host_terminal_identity_without_opening_devices(self):
        master, slave = os.openpty()
        controller = self.enterContext(os.fdopen(master, "rb", buffering=0))
        terminal = self.enterContext(os.fdopen(slave, "rb", buffering=0))
        child = self.process("-w", self.workspace, stdin=slave, WAIT="guest")
        self.wait_for(child, "guest")
        with (patch("os.open", self.guard_device_open(os.open)), patch("builtins.open", self.guard_device_open(open)),
              patch("io.open", self.guard_device_open(io.open))):
            self.assertEqual(self.cli("ps", "--format", "json"), 0)
        row, = json.loads(self.output.getvalue())
        self.assertEqual(row["tty"], Path(os.ttyname(slave)).name)
        child.kill()
        self.finish(child, -9)
        controller.close()
        terminal.close()
        # Some hosts retain the device node after the last descriptor closes.
        scandir = os.scandir

        def unavailable_devices(path):
            if str(path) in ("/dev", "/dev/pts"):
                raise FileNotFoundError
            return scandir(path)

        with patch("os.scandir", unavailable_devices):
            self.assertEqual(self.cli("ps", "--format", "json"), 0)
        row, = json.loads(self.output.getvalue())
        self.assertEqual(row["tty"], "?")

    def test_ps_does_not_attribute_a_terminal_to_an_unverified_owner(self):
        self.hold_guest()
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        info = os.fstat(slave)
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            owner, = record["processes"].values()
            owner["proof"]["terminal"] = f"{info.st_dev}:{info.st_ino}:{info.st_rdev}"
            persistent.save_project(state, key, record)
        self.assertEqual(self.cli("ps", "--format", "json"), 1)
        row, = json.loads(self.output.getvalue())
        self.assertEqual((row["state"], row["tty"]), ("unknown", "?"))

    def prevent_blocking_inventory_locks(self):
        flock = fcntl.flock

        def bounded_lock(fd, operation):
            if operation & (fcntl.LOCK_EX | fcntl.LOCK_SH) and not operation & fcntl.LOCK_NB:
                self.fail("blocking lock during inventory")
            return flock(fd, operation)

        return patch("fcntl.flock", bounded_lock)

    def test_ps_busy_workspace_does_not_hide_a_peer_or_block_targeted_inspection(self):
        self.hold_guest()
        other = self.home / "other"
        other.mkdir()
        self.wait_for(self.process("-w", other, WAIT="guest", NAME="peer"), "peer")
        key, _ = persistent.project_identity(other)
        target = self.sandbox()
        with persistent.state_lock(key), self.prevent_blocking_inventory_locks():
            self.assertEqual(self.cli("ps", target, "--format", "json"), 0)
            self.assertEqual(self.cli("ps", "--format", "json"), 1)
            self.assertIn(key, self.errors.getvalue())
            row, = json.loads(self.output.getvalue())
            self.assertEqual((row["id"], row["state"]), (target, "running"))

    def test_ps_table_and_quiet_preserve_identifiers_and_escape_paths(self):
        self.workspace = self.workspace.rename(self.home / "work[red]\x1b[2J\n")
        self.hold_guest()
        name = self.sandbox()
        process = self.calls("release")[0][1]["process"]
        for args in [(), (name[6:18],)]:
            self.assertEqual(self.cli("ps", *args, "--format", "table"), 0)
            header, row = self.output.getvalue().splitlines()
            expected = "ID IMAGE TRUST STATE PROCESS ID ENVIRONMENT COMMAND UPTIME TTY WORKSPACE"
            self.assertEqual(header.split(), expected.split())
            self.assertRegex(row.split()[7], r"^\d+s$")
            self.assertEqual(row.split(), [name[6:18], "ubuntu", "host", "running", process[:12],
                                           self.calls("ensure")[0][1]["slot"][:12], "bash", row.split()[7], "-",
                                           r"~/work[red]\x1b[2J\n"])
        for flag in ("-q", "--quiet"):
            self.assertEqual(self.cli("ps", flag), 0)
            self.assertEqual(self.output.getvalue().splitlines(), [process[:12]])

    def test_ps_narrow_collision_keeps_full_ids_and_unknown_rows(self):
        self.lose_owner(self.workspace)
        name = self.sandbox()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            record = persistent.read_project(state, project.stem)
            process, = record["processes"]
            peer = change_last_hex_digit(process)
            record["processes"][peer] = record["processes"][process]
            persistent.save_project(state, project.stem, record)
        (project.parent / (change_last_hex_digit(name) + ".json")).touch(mode=0o600)
        self.assertEqual(self.cli("ps", name[6:18]), 1)
        self.assertIn("ambiguous", self.errors.getvalue())
        self.assertEqual(self.cli("ps", "-q"), 1)
        self.assertCountEqual(self.output.getvalue().splitlines(), [process, peer], self.errors.getvalue())
        with patch.dict(os.environ, COLUMNS="32", TERM="xterm", NO_COLOR="", FORCE_COLOR="1"):
            self.assertEqual(self.cli("ps", name, is_terminal=True), 1)
        table = self.output.getvalue()
        self.assertNotIn("\x1b", table)
        for value in (name, process, peer, "unknown", "lost"):
            self.assertIn(value, table.split())

    def set_run_version(self, version):
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            record = persistent.read_project(state, project.stem)
            if version is None:
                del record["runtime_version"]
            else:
                record["runtime_version"] = version
            persistent.save_project(state, project.stem, record)
        return project

    def test_version_gate_requires_visible_consent_even_for_patch_downgrade(self):
        self.hold_guest()
        project = self.set_run_version("10.20.31")
        before = project.read_bytes()
        with patch.object(persistent, "get_version", return_value="10.20.30"):
            with self.assertRaises(SystemExit) as error:
                self.cli("-w", self.workspace)
            for detail in ("terminal", "sbx ls", "sbx stop"):
                self.assertIn(detail, str(error.exception) + self.errors.getvalue())
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["\n"], "codex")
            preview = self.errors.getvalue()
            for detail in ("10.20.30", "10.20.31", self.sandbox(), self.workspace.name, "unsaved", "discard",
                           "mounted host", "[y/N]", "continue", "sbx ls", "sbx stop"):
                self.assertIn(detail, preview)
        self.assertEqual(project.read_bytes(), before)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("release")), 1)

    def test_version_gate_continues_custom_launch_without_touching_compatible_peer(self):
        peer = self.home / "peer"
        peer.mkdir()
        with patch.object(self, "workspace", peer):
            compatible = self.create_idle_vm()
        self.hold_guest()
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            persistent.save_project(state, key, dict(record, runtime_version="10.20.31"))
        self.build_studio(["/bin/bash", "-l"])
        old_run = record["run_id"]
        peer_run = self.calls("start")[0][1]
        previous = len(self.calls("workspace-invoke"))
        terminal = io.StringIO("yes\n")
        terminal.isatty = lambda: True
        with patch("sys.stdin", terminal):
            self.assertEqual(self.cli("studio", "-w", self.workspace, "--", "--noprofile", is_terminal=True), 0)
        self.assertNotEqual(self.sandbox(1), self.sandbox(2))
        self.assertFalse(self.root(1).exists())
        preview = self.errors.getvalue()
        self.assertEqual(preview.count("[y/N]"), 1)
        self.assertNotIn(compatible, preview)
        invoked = [request["run"]["id"] for _, request in self.calls("workspace-invoke")[previous:]]
        self.assertIn(old_run, invoked)
        self.assertNotIn(peer_run, invoked)
        run, command = self.container.guest_commands[-1]
        self.assertEqual(command, ["/bin/bash", "-l", "--noprofile"])
        self.assertNotEqual(run, old_run)
        self.assertEqual(self.calls("stop"), [["stop", old_run], ["stop", run]])
        self.assertEqual(len(self.calls("workspace-provision")), 3)

    def test_version_gate_requires_stopped_monitors_and_gateway_to_retire(self):
        self.leave_detached_workspace()
        generation = self.calls("start")[0][1]
        endpoint = self.state / "operations" / f"{generation}.sock"
        endpoint.touch()
        other = self.home / "other"
        other.mkdir()
        for path in (self.workspace, other):
            with self.subTest(path=path), self.assertRaisesRegex(SystemExit, "monitor"):
                self.cli("-w", path)
        endpoint.unlink()
        with persistent.state_lock("fixture") as state, persistent.open_lease(state, "network-" + generation):
            with self.assertRaisesRegex(SystemExit, "network"):
                self.cli("-w", other)
        self.assertEqual(len(self.calls("workspace-create")), 1)

    def test_version_gate_rechecks_before_join_and_create(self):
        peer = self.home / "peer"
        peer.mkdir()
        with patch.object(self, "workspace", peer):
            self.create_idle_vm()
        key, _ = persistent.project_identity(peer)
        self.hold_guest()
        other = self.home / "other"
        other.mkdir()
        with persistent.state_lock("fixture") as state:
            original = persistent.read_project(state, key)

            def change_peer(event):
                if event[0] == trigger:
                    persistent.save_project(state, key, dict(original, runtime_version="10.20.31"))

            for path, trigger in ((self.workspace, "workspace-verify"), (other, "workspace-detached")):
                persistent.save_project(state, key, original)
                with self.subTest(path=path), patch.object(self.container, "before", change_peer):
                    with self.assertRaisesRegex(SystemExit, "sbx ls"):
                        self.cli("codex", "-w", path)
                    self.assertEqual(len(self.calls("workspace-create")), 2)
                    self.assertEqual(len(self.calls("release")), 2)
                    self.assertFalse(self.calls("stop"))

    def test_version_gate_rejects_unverifiable_active_disk_even_for_compatible_peer(self):
        self.create_idle_vm()
        self.root().chmod(0o644)
        other = self.home / "other"
        other.mkdir()
        with self.assertRaisesRegex(SystemExit, "disk"):
            self.cli("-w", other)
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        self.assertFalse(self.calls("stop"))

    def test_version_gate_refuses_malformed_mismatch_without_stopping_it(self):
        self.create_idle_vm()
        project = self.set_run_version("10.20.31")
        with persistent.state_lock(project.stem) as state:
            record = persistent.read_project(state, project.stem)
            del record["network"]
            persistent.save_project(state, project.stem, record)
        before = project.read_bytes()
        with self.assertRaisesRegex(SystemExit, "network"):
            self.launch_with_answers(["y\n"])
        self.assertEqual(project.read_bytes(), before)
        self.assertFalse(self.calls("stop"))

    def test_version_gate_blocks_bad_records_with_safe_guidance(self):
        self.create_idle_vm()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        other = self.home / "other"
        other.mkdir()
        for path in (project, project.parent / (self.sandbox() + ".json")):
            before = path.read_bytes()
            path.write_text("{}")
            with self.assertRaises(SystemExit) as error:
                self.cli("-w", other)
            self.assertIn("sbx ls", str(error.exception) + self.errors.getvalue())
            self.assertEqual(path.read_text(), "{}")
            path.write_bytes(before)
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        self.assertFalse(self.calls("stop"))

    def test_version_gate_revalidates_requested_workspace_before_stopping_peers(self):
        self.create_idle_vm()
        self.set_run_version("10.20.31")
        other = self.home / "other"
        other.mkdir()

        def change_settings():
            self.write_project_config("default_image: codex")
            return "y\n"

        with patch.object(self, "workspace", other), self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers([change_settings])
        self.assertFalse(self.calls("stop"))

    def test_version_gate_waits_for_requested_workspace_after_confirmation(self):
        self.create_idle_vm()
        self.set_run_version("10.20.31")
        generation = self.calls("start")[0][1]
        key, _ = persistent.project_identity(self.workspace)
        competitor = self.enterContext(ExitStack())

        def approve():
            competitor.enter_context(persistent.state_lock(key))
            self.release_after_contention(clock, competitor)
            return "y\n"

        with patch.object(persistent, "time", wraps=time) as clock:
            self.assertEqual(self.launch_with_answers([approve]), 0)
        self.assertEqual(self.calls("stop").count(["stop", generation]), 1)
        self.assertEqual(len(self.calls("start")), 2)

    def test_version_gate_rejects_new_target_during_confirmation(self):
        self.create_idle_vm()
        self.set_run_version("10.20.31")
        other = self.home / "other"
        other.mkdir()

        def create_target():
            with patch.object(persistent, "get_version", return_value="10.20.31"):
                self.create_idle_vm()
            return "y\n"

        with patch.object(self, "workspace", other), self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers([create_target])
        self.assertEqual(len(self.calls("release")), 2)
        self.assertNotIn(["stop", self.calls("start")[0][1]], self.calls("stop"))

    def test_version_gate_rejects_changed_selection_and_waits_for_retirement(self):
        self.create_idle_vm()
        self.set_run_version("10.20.31")
        generation = self.calls("start")[0][1]
        other = self.home / "other"
        other.mkdir()

        def change_version():
            self.set_run_version("10.20.32")
            return "y\n"

        with patch.object(self, "workspace", other):
            with self.assertRaisesRegex(SystemExit, "changed"):
                self.launch_with_answers([change_version])
            self.assertFalse(self.calls("stop"))
            with persistent.state_lock("reap-" + generation), patch.object(ownership, "time", wraps=time) as clock:
                clock.monotonic.side_effect = range(100)
                clock.sleep.return_value = None
                terminal = io.StringIO("y\n")
                terminal.isatty = lambda: True
                with patch("sys.stdin", terminal), self.assertRaises(SystemExit):
                    self.cli("-w", other, is_terminal=True)
            self.assertIn("monitor", self.errors.getvalue())
            self.assertEqual(self.calls("stop"), [["stop", generation]])
            self.assertEqual(len(self.calls("workspace-provision")), 1)
            self.assertEqual(self.cli("-w", other), 0)

    def test_version_gate_stop_failure_cancels_launch(self):
        self.create_idle_vm()
        self.set_run_version("10.20.31")
        self.container.failed_stop_state = "running"
        with self.assertRaises(SystemExit):
            self.launch_with_answers(["y\n"])
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertEqual(len(self.calls("release")), 1)
        self.assertIn("sbx ls", self.errors.getvalue())

    def test_version_gate_unknown_run_blocks_join_and_unrelated_launch(self):
        self.hold_guest()
        project = self.set_run_version(None)
        before = project.read_bytes()
        other = self.home / "other"
        other.mkdir()
        for args in (("codex", "-w", self.workspace), ("-w", other, "--no-config")):
            with self.assertRaises(SystemExit) as error:
                self.cli(*args)
            for detail in ("unknown", self.sandbox(), "sbx ls", "sbx stop"):
                self.assertIn(detail, str(error.exception) + self.errors.getvalue())
            self.assertEqual(project.read_bytes(), before)
            self.assertEqual(len(self.calls("release")), 1)
            self.assertEqual(len(self.calls("workspace-provision")), 1)
            self.assertFalse(self.calls("stop", "delete"))

    def test_ls_json_reports_only_the_recorded_runtime_version(self):
        self.hold_guest()
        for version in ("10.20.30", None):
            project = self.set_run_version(version)
            before = project.read_bytes()
            for target in ([], [self.sandbox()]):
                with self.subTest(version=version, target=target):
                    self.assertEqual(self.cli("ls", *target, "--format", "json"), 0)
                    data = json.loads(self.output.getvalue())
                    row = data if target else data[0]
                    self.assertEqual((row["state"], row["runtime_version"]), ("running", version))
                    self.assertEqual(project.read_bytes(), before)

    def test_ls_warns_only_for_selected_unverified_or_different_runs(self):
        self.assertEqual(self.cli("--version"), 0)
        installed = self.output.getvalue().split()[1]
        self.hold_guest()
        short = self.sandbox()[6:18]
        self.assertEqual(self.cli("ls", "-q"), 0)
        self.assertEqual(self.errors.getvalue(), "")
        different = "10.20.30" if installed != "10.20.30" else "11.0.0"
        for version in (different, None):
            self.set_run_version(version)
            with patch.dict(os.environ, FORCE_COLOR="1"):
                self.assertEqual(self.cli("ls", "--running", "-q"), 0)
            self.assertEqual(self.output.getvalue().splitlines(), [short])
            warning = self.errors.getvalue()
            self.assertNotIn("\x1b", warning)
            for value in (short, installed, version or "unknown", "warning"):
                self.assertIn(value, warning.lower())
            self.assertEqual(self.cli("ls", short, "--format", "json"), 0)
            self.assertEqual(json.loads(self.output.getvalue())["state"], "running")
            self.assertIn(short, self.errors.getvalue())
            self.terminal_inventory(32, target=short)
            warning = Text.from_ansi(self.errors.getvalue())
            self.assert_color(warning, "WARNING:", "yellow")
            for value in (short, installed, version or "unknown"):
                self.assertIn(value, warning.plain)

    def test_ls_omits_finished_workspaces(self):
        for flags in ([], ["--no-config"]):
            self.assertEqual(self.cli(*flags, "-w", self.workspace), 0)
        self.assertEqual(self.cli("ls", "--format", "json"), 0)
        self.assertEqual(json.loads(self.output.getvalue()), [])

    def test_ls_target_checks_only_selected_workspace(self):
        self.hold_guest()
        other = self.home / "other"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm()
        self.root(1).unlink()
        name = self.sandbox()
        for target in (name, name[6:18]):
            self.assertEqual(self.cli("ls", target, "--format", "json"), 0)
            row = json.loads(self.output.getvalue())
            self.assertEqual(row["id"], name)
            self.assert_inventory_row(name, "running", 1)
        index = self.state / "workspaces" / f"{self.sandbox()}.json"
        index.write_text(json.dumps({**json.loads(index.read_text()), "token": "secret"}))
        self.assertEqual(self.cli("ls", name, "--format", "json"), 1)
        self.assertNotIn("secret", self.errors.getvalue() + self.output.getvalue())
        self.assertIn("index", self.errors.getvalue())

    def test_ls_counts_active_processes_across_environments(self):
        self.write_network_policy("{reverse: [8000]}")
        self.hold_guest()
        second = self.process("codex", "-w", self.workspace, WAIT="guest", NAME="other")
        self.wait_for(second, "other")
        name = self.sandbox()
        self.assertEqual(self.cli("ls", "--format", "table"), 0)
        header, row = self.output.getvalue().splitlines()
        for label in ("PROCESSES", "ENVIRONMENTS"):
            self.assertEqual(row.split()[header.split().index(label)], "2")
        self.assertNotIn("DISK", header)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        details = json.loads(self.output.getvalue())
        self.assertNotIn("disk_bytes", details)
        self.assertNotIn("slots", details)
        self.assertEqual((details["processes"], details["environment_count"]), (2, 2))
        self.assertEqual(details["ports"], {"forward": [], "reverse": [8000]})
        self.assertCountEqual([(item["image"], item["trust"], item["processes"], item["source"], item["mode"])
                               for item in details["environments"]],
                              [(image, "host", 1, "builtin", "shared") for image in ("ubuntu", "codex")])
        self.assertEqual(self.cli("ls", name), 0)
        for value in ("ENVIRONMENTS", "IMAGE", "SOURCE", "MODE", "reverse", "8000"):
            self.assertIn(value, self.output.getvalue())

    def test_ls_verified_running_resources(self):
        self.hold_guest()
        vm = json.loads(self.disk().read_text())
        vm["configuration"]["resources"] = {"cpus": 3, "memoryInBytes": 2**31}
        started = int(time.time()) - 125
        vm["status"]["startedDate"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(started))
        self.disk().write_text(json.dumps(vm))
        self.assertEqual(self.cli("ls", "--format", "json"), 0)
        row, = json.loads(self.output.getvalue())
        self.assertEqual((row["state"], row["cpus"], row["memory_bytes"], row["processes"]), ("running", 3, 2**31, 1))
        self.assertGreaterEqual(row["uptime_seconds"], 125)
        self.assertLessEqual(row["uptime_seconds"], int(time.time()) - started)
        vm["configuration"]["resources"] = {"cpus": True, "memoryInBytes": -1}
        vm["status"]["startedDate"] = "invalid"
        self.disk().write_text(json.dumps(vm))
        self.assertEqual(self.cli("ls", "--format", "json"), 0)
        row, = json.loads(self.output.getvalue())
        self.assertEqual((row["cpus"], row["memory_bytes"], row["uptime_seconds"]), (None, None, None))

    def test_ls_filters_quiet_workspace_ids(self):
        other = self.home / "other"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm()
        self.hold_guest()
        for flag in ("-q", "--quiet"):
            self.assertEqual(self.cli("ls", "--running", flag), 0)
            self.assertEqual(self.output.getvalue().splitlines(), [self.sandbox(1)[6:18]])
        self.assertEqual(self.cli("ls", "--running", "--format", "json"), 0)
        row, = json.loads(self.output.getvalue())
        self.assertEqual(row["id"], self.sandbox(1))
        for args in (("--running", "--stopped"), ("-s",), ("-q", "--format", "json")):
            with self.assertRaises(SystemExit) as error:
                self.cli("ls", *args)
            self.assertEqual(error.exception.code, 2)

    def test_empty_workspace_inventory_reports_orphan_runtime_without_creating_state(self):
        name = "sbx-p-" + "a" * 32
        private = self.state.parent
        directory = private / "runtime" / name
        for path in (private, directory.parent, directory):
            path.mkdir(mode=0o700)
        disk = directory / "disk.ext4"
        disk.write_bytes(b"preserve")
        disk.chmod(0o600)
        for folder in (None, self.state, self.state / "workspaces", self.state / "locks"):
            if folder is not None:
                folder.mkdir(mode=0o700)
                if folder.name == "locks":
                    (folder / "startup.lock").touch(mode=0o600)
            before = set(private.rglob("*"))
            for action in ("ls", "ps"):
                with self.subTest(folder=folder, action=action):
                    self.assertEqual(self.cli(action, "--format", "json"), 1)
                    self.assertIn(f"cannot verify ownership of {name}", self.errors.getvalue())
                    self.assertEqual(json.loads(self.output.getvalue()), [])
                    self.assertEqual(set(private.rglob("*")), before)
                    self.assertEqual(disk.read_bytes(), b"preserve")

    def test_empty_inventory_still_observes_startup_contention(self):
        with persistent.state_lock("startup"):
            self.assertEqual(self.cli("ls"), 1)
            self.assertIn("cannot lock ~/.sbx/state/locks/startup.lock", self.errors.getvalue())

    def test_missing_workspace_inventory_uses_workspace_id_diagnostic(self):
        name = "sbx-p-" + "a" * 32
        self.assertEqual(self.cli("ls", name), 1)
        self.assertIn(f"unknown Workspace ID {name}", self.errors.getvalue())
        self.assertFalse(self.state.exists())

    def test_empty_state_directories_do_not_require_inventory_locks(self):
        self.state.mkdir(mode=0o700, parents=True)
        for family in ("images", "workspaces", "operations", "locks"):
            (self.state / family).mkdir(mode=0o700)
        for action in ("ls", "ps"):
            with self.subTest(action=action):
                self.assertEqual(self.cli(action, "--format", "json"), 0)
                self.assertEqual(json.loads(self.output.getvalue()), [])
                self.assertEqual(list((self.state / "locks").iterdir()), [])

    def test_completed_launch_syncs_locks_required_by_read_only_inventory(self):
        locks = self.state / "locks"
        synced = set()
        fsync = os.fsync

        def sync(fd):
            fsync(fd)
            if locks.exists() and os.path.samefile(locks, fd):
                synced.update(locks.iterdir())

        with patch("os.fsync", side_effect=sync):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        for pattern in ("startup.lock", "project-*.lock"):
            lock, = locks.glob(pattern)
            self.assertIn(lock, synced)
        create, = self.calls("workspace-create")
        disk = create[1]["disk"]
        runtime_lock = locks / f"disk-{disk['device']}-{disk['inode']}.lock"
        self.assertTrue(runtime_lock.is_file())
        self.assertIn(runtime_lock, synced)

    def test_inventory_must_revalidate_reservations_without_recreating_a_lost_startup_lock(self):
        self.create_idle_vm()
        startup = self.state / "locks/startup.lock"

        def remove_lock(args):
            if args[0] == "inspect" and startup.exists():
                startup.unlink()

        self.container.before = remove_lock
        self.assertEqual(self.cli("ls"), 1)
        self.assertFalse(startup.exists())
        self.assertIn("cannot lock", self.errors.getvalue())

    def test_inventory_cannot_recreate_missing_workspace_locks(self):
        self.create_idle_vm()
        project, = self.state.glob("locks/project-*.lock")
        project.unlink()
        self.assertEqual(self.cli("ls"), 1)
        self.assertFalse(project.exists())

    def test_ls_busy_locks_do_not_block_other_workspaces(self):
        other = self.home / "other"
        other.mkdir()
        for workspace in (self.workspace, other):
            with patch.object(self, "workspace", workspace):
                self.create_idle_vm()
        key, _ = persistent.project_identity(self.workspace)
        for lock in (key, "startup"):
            with persistent.state_lock(lock), self.prevent_blocking_inventory_locks():
                self.assertEqual(self.cli("ls", "--format", "json"), 1)
                self.assertIn(lock, self.errors.getvalue())
                ids = [row["id"] for row in json.loads(self.output.getvalue())]
                self.assertEqual(ids, [self.sandbox(1)] if lock == key else [])

    def test_ls_failed_peer_check_keeps_other_workspaces(self):
        other = self.home / "other"
        other.mkdir()
        for workspace in (self.workspace, other):
            with patch.object(self, "workspace", workspace):
                self.create_idle_vm()
        failures = [1]

        def fail_first_listing(command, **kwargs):
            if command[1] == "inspect" and failures:
                return subprocess.CompletedProcess(command, failures.pop(), b"", b"private-marker")
            return self.container(command, **kwargs)

        with patch("subprocess.run", side_effect=fail_first_listing):
            self.assertEqual(self.cli("ls", "--format", "json"), 1)
        rows = json.loads(self.output.getvalue())
        self.assertCountEqual([row["state"] for row in rows], ["unknown", "recovery"])
        self.assertIn("verify", self.errors.getvalue())
        self.assertNotIn("private-marker", self.errors.getvalue() + self.output.getvalue())

    def test_ls_bounds_container_and_trust_checks(self):
        self.create_idle_vm()
        with patch.object(self, "workspace", self.home / "other"):
            self.workspace.mkdir()
            detached = self.leave_detached_workspace()
        for action in ("inspect", "list", "host-cas"):
            def timeout(command, **kwargs):
                if command[1] == action:
                    self.assertGreater(kwargs.get("timeout") or 0, 0, action)
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                return self.container(command, **kwargs)

            with patch("subprocess.run", side_effect=timeout):
                target = detached if action == "list" else self.sandbox()
                self.assertEqual(self.cli("ls", target, "--format", "json"), int(action != "host-cas"))
            row = json.loads(self.output.getvalue())
            if action == "list":
                self.assertEqual(row["state"], "unknown")
                self.assertIn("timed out", self.errors.getvalue())
            elif action == "inspect":
                self.assertEqual(row["state"], "unknown")
                self.assertIn("verify", self.errors.getvalue())
            else:
                self.assertEqual(row["environments"][0]["notes"], ["stale-trust"])

    def terminal_inventory(self, width=120, status=0, target=None, **environment):
        with patch.dict(os.environ, {
            "HOME": str(self.home), "TERM": "xterm", "COLUMNS": str(width), **environment,
        }, clear=True):
            args = ["ls", target] if target else ["ls"]
            self.assertEqual(self.cli(*args, is_terminal=True), status, self.errors.getvalue())
        return Text.from_ansi(self.output.getvalue())

    def assert_color(self, table, label, color):
        self.assertIn(label, table.plain)
        style = table.get_style_at_offset(Console(), table.plain.index(label))
        self.assertIsNotNone(style.color)
        self.assertEqual(style.color.number, Color.parse(color).number)

    def assert_inventory_row(self, name, status, count, *notices, image="ubuntu", trust="host", workspace=None):
        row = json.loads(self.output.getvalue())
        self.assertEqual((row["id"], row["state"], row["access"]), (name, status, "rw"))
        self.assertEqual(row["workspace"], str(workspace or self.workspace))
        self.assertEqual(row["processes"], count)
        if status in ("unresolved-create", "unresolved-start", "unresolved-stop", "unresolved-delete",
                      "unresolved-admit", "unresolved-provision"):
            self.assertFalse(row["environments"])
            return
        matches = [slot for slot in row["environments"] if slot["image"] == image and slot["trust"] == trust]
        self.assertEqual(len(matches), 1, row)
        self.assertEqual(matches[0]["processes"], count)
        self.assertCountEqual(matches[0]["notes"], notices)

    def enable_roots(self):
        self.addCleanup(os.umask, os.umask(0o077))
        (self.home / ".sbx").mkdir(exist_ok=True)
        anchor = self.home / "host-cas"
        anchor.write_bytes(CA)
        return anchor

    def test_only_unprivileged_decimal_launch_ports(self):
        for short, option in (("-f", "--forward"), ("-r", "--reverse")):
            with patch("shutil.which", return_value=None), self.assertRaisesRegex(SystemExit, "Apple Container"):
                self.cli(short, "1024", "ubuntu", "-w", self.workspace, option + "=65535")
            for value in (
                "0", "1023", "65536", "-1", "+3000", "3_000", "３０００", "*:3000", "127.0.0.1:3000", "3000;id",
            ):
                with self.subTest(option=option, value=value), self.assertRaises(SystemExit) as error:
                    self.cli("-w", self.workspace, option, value)
                self.assertEqual(error.exception.code, 2)
            for command in [("build", "ubuntu"), ("ls",)]:
                with self.assertRaises(SystemExit) as error:
                    self.cli(*command, option, "3000")
                self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()

    def test_removed_publish_is_not_an_alias_for_launch_ports(self):
        with self.assertRaises(SystemExit) as error:
            self.cli("--publish", "3000", "-w", self.workspace)
        self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()

    def available_port(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]

    def wait_for_publication(self, port, active):
        deadline = time.monotonic() + 4
        while True:
            try:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                if active:
                    return
            else:
                if not active:
                    return
            if time.monotonic() > deadline:
                self.fail(f"port {port} did not become {'busy' if active else 'free'}")
            time.sleep(0.02)

    def test_publish_tracks_only_requested_live_listeners(self):
        first, second, private = (self.available_port() for _ in range(3))
        listening = self.home / "listening"
        listening.write_text(f"{first} {private}")
        listeners = self.home / "listeners"
        listeners.touch()

        def terminal(args):
            if args[:2] != ["exec", "-it"]:
                return
            self.wait_for_publication(first, True)
            self.wait_for_publication(second, False)
            self.wait_for_publication(private, False)
            listening.write_text(str(second))
            self.wait_for_publication(first, False)
            self.wait_for_publication(second, True)
            listening.write_text(f"{first} {second}")
            self.wait_for_publication(first, True)

        self.container.before = terminal
        self.container.status = 37
        self.assertEqual(self.cli("--forward", first, "-w", self.workspace, "--forward", second), 37)
        observed = {tuple(json.loads(line)) for line in listeners.read_text().splitlines()}
        self.assertEqual(observed, {("127.0.0.1", port) for port in (first, second)})
        self.wait_for_publication(first, False)
        self.wait_for_publication(second, False)

    def test_publish_conflict_reports_port_and_leaves_owned_listener_alone(self):
        with socket.create_server(("127.0.0.1", 0)) as canary:
            canary.settimeout(2)
            address = canary.getsockname()
            other = self.available_port()
            (self.home / "listening").write_text(f"{address[1]} {other}")

            def terminal(args):
                if args[:2] == ["exec", "-it"]:
                    self.wait_for_publication(other, True)
                    with socket.create_connection(address, timeout=2) as client, canary.accept()[0] as server:
                        server.sendall(b"owned")
                        self.assertEqual(client.recv(5), b"owned")

            self.container.before = terminal
            self.assertEqual(
                self.cli("--forward", address[1], "--forward", other, "-w", self.workspace), 0,
            )
            self.assertIn(f"127.0.0.1:{address[1]}", self.errors.getvalue())
            self.assertIn("another port", self.errors.getvalue())
            self.wait_for_publication(other, False)

    def assert_publish_without_exec_noise(self, port):
        with tempfile.TemporaryFile() as errors, redirect_descriptor(2, errors.fileno()):
            self.assertEqual(self.cli("-w", self.workspace, "--forward", port), 0)
            errors.seek(0)
            self.assertNotIn(b"private-marker", errors.read())
        self.assertNotIn("private-marker", self.errors.getvalue())

    def test_publish_rejects_invalid_oversized_or_partial_guest_reports(self):
        port = self.available_port()

        listeners = self.home / "listeners"
        for data in (b"?\n", b"4\nprivate-marker", b"4" * 1048576, b"4"):
            with self.subTest(length=len(data)), tempfile.TemporaryFile() as errors, redirect_descriptor(2, errors.fileno()):
                listeners.write_text("")
                (self.home / "invalid").write_bytes(data)
                with self.assertRaisesRegex(SystemExit, "cannot start the port monitor") as failure:
                    self.cli("-w", self.workspace, "--forward", port)
                self.assertNotIn("private-marker", str(failure.exception) + self.errors.getvalue())
                errors.seek(0)
                self.assertNotIn(b"private-marker", errors.read())
                self.assertEqual(listeners.read_text(), "")
                self.assertFalse(self.calls("release"))
                self.assert_no_leases()

    def test_publish_ignores_guest_reply_after_terminal_exit(self):
        port = self.available_port()
        (self.home / "listening").write_text("")
        delay = self.home / "delay"
        listeners = self.home / "listeners"
        listeners.touch()

        def terminal(args):
            if args[:2] == ["exec", "-it"]:
                delay.touch()
                deadline = time.monotonic() + 3
                while not (self.home / "pending").exists():
                    if time.monotonic() > deadline:
                        self.fail("monitor did not start")
                    time.sleep(0.01)
                (self.home / "listening").write_text(str(port))

        self.container.before = terminal
        try:
            self.assertEqual(self.cli("-w", self.workspace, "--forward", port), 0)
            monitor = int(delay.read_text())
        finally:
            delay.unlink(missing_ok=True)
        self.wait_for_exit(monitor)
        self.assertEqual(listeners.read_text(), "")

    def test_publish_relays_binary_streams_in_both_directions_without_exec_noise(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))

        def terminal(args):
            if args[:2] != ["exec", "-it"]:
                return
            self.wait_for_publication(port, True)
            with socket.create_connection(("127.0.0.1", port), timeout=3) as client, client.makefile("rb") as response:
                greeting = b"\xff" + str(port).encode()
                self.assertEqual(response.read(len(greeting)), greeting)
                body = bytes(range(256)) * 128
                client.sendall(body)
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(response.read(), body + b"\x00END")

        self.container.before = terminal
        self.assert_publish_without_exec_noise(port)

    def test_publish_listener_loss_releases_open_clients_before_restart(self):
        port = self.available_port()
        listening = self.home / "listening"
        listening.write_text(str(port))

        def terminal(args):
            if args[:2] != ["exec", "-it"]:
                return
            self.wait_for_publication(port, True)
            with socket.create_connection(("127.0.0.1", port), timeout=3) as client, client.makefile("rb") as response:
                greeting = b"\xff" + str(port).encode()
                self.assertEqual(response.read(len(greeting)), greeting)
                listening.write_text("")
                try:
                    self.assertEqual(response.read(1), b"")
                except ConnectionResetError:
                    pass
            self.wait_for_publication(port, False)
            listening.write_text(str(port))
            self.wait_for_publication(port, True)

        self.container.before = terminal
        self.assertEqual(self.cli("-w", self.workspace, "--forward", port), 0)
        self.wait_for_publication(port, False)

    def test_no_arguments_use_the_current_workspace(self):
        with chdir(self.workspace):
            self.assertEqual(self.cli(), 0)
        self.assertEqual({call[1]["workspace"] for call in self.calls("workspace-create")}, {str(self.workspace)})
        self.assertFalse(self.root().exists())

    def test_guest_arguments_do_not_select_a_workspace_or_change_the_image_command(self):
        (self.workspace / "ls").mkdir()
        with chdir(self.workspace):
            self.assertEqual(self.cli("--", "ls"), 0)
            self.assertEqual(self.cli("ubuntu", "--"), 0)
            self.assertEqual(self.cli(), 0)
        first, second, third = (run for _, run in self.calls("start"))
        self.assertEqual(self.container.guest_commands, [
            (first, ["/bin/bash", "ls"]), (second, ["/bin/bash"]), (third, ["/bin/bash"]),
        ])
        self.assertEqual({call[1]["workspace"] for call in self.calls("workspace-create")}, {str(self.workspace)})
        self.assertFalse(self.root().exists())

    def test_image_name_selects_the_image_even_when_a_directory_matches(self):
        (self.workspace / "claude").mkdir()
        with chdir(self.workspace):
            self.assertEqual(self.cli("claude"), 0)
        name = self.calls("start")[0][1]
        self.assertEqual(self.container.guest_commands, [(name, ["claude"])])
        self.assertEqual({call[1]["workspace"] for call in self.calls("workspace-create")}, {str(self.workspace)})
        self.assertFalse(self.root().exists())

    def test_default_image_selects_the_same_image_for_each_run(self):
        config = self.home / ".sbx/config.yaml"
        config.parent.mkdir(mode=0o700)
        config.write_text("default_image: codex")
        config.chmod(0o600)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("workspace-provision")), 3)
        self.assertEqual(self.container.guest_commands, [(run, ["codex"]) for _, run in self.calls("start")])
        self.assert_boots(3)

    def test_guest_arguments_are_local_to_each_join_and_never_saved(self):
        config = self.home / ".sbx/config.yaml"
        config.parent.mkdir(mode=0o700)
        config.write_text("default_image: claude")
        config.chmod(0o600)
        state = self.home / ".sbx/state"
        first_argument = "first-argument"
        next_argument = "next-argument"

        def assert_arguments_not_saved():
            for path in state.rglob("*"):
                if path.is_symlink() or not path.is_file():
                    continue
                data = path.read_bytes()
                for value in (first_argument, next_argument):
                    self.assertNotIn(value.encode(), data, path)

        first = self.process("-w", self.workspace, "-r", "8080", "--", first_argument, WAIT="guest")
        marker = self.wait_for(first, "guest")
        try:
            project, = state.glob("workspaces/project-*.json")
            before = json.loads(project.read_text())
            name = before["run_id"]
            arguments = [next_argument, "--no-config", "-r", "9090", "-w", "other", "--", "-f"]
            self.container.after_guest = Mock(side_effect=assert_arguments_not_saved)
            with chdir(self.workspace):
                self.assertEqual(self.cli("claude", "--", "--help"), 0)
                self.assertEqual(self.cli("--", *arguments, is_terminal=True), 0)
            self.assertEqual(self.container.after_guest.call_count, 2)
            self.assertEqual(self.container.guest_commands, [
                (name, ["claude", "--help"]), (name, ["claude", *arguments]),
            ])
            self.assertIn("host.sbx:8080", self.errors.getvalue())
            self.assertEqual(json.loads(project.read_text())["network"], before["network"])
            self.assertEqual(self.calls("start", "stop"), [["start", name]])
            assert_arguments_not_saved()
            for value in (first_argument, next_argument):
                self.assertNotIn(value, self.output.getvalue() + self.errors.getvalue())
        finally:
            marker.unlink()
            self.finish(first, 0)
        assert_arguments_not_saved()

    def test_relative_or_empty_home_cannot_select_global_state_from_the_current_directory(self):
        with chdir(self.workspace), patch("shutil.which", return_value=None):
            for home in (".", ""):
                for args in (("ls",), ("build", "ubuntu", "--no-config")):
                    with self.subTest(home=home, args=args), patch.dict(os.environ, HOME=home):
                        with self.assertRaises(SystemExit) as failure:
                            self.cli(*args)
                        self.assertIn("HOME", str(failure.exception) + self.errors.getvalue())
        self.assertFalse((self.workspace / ".sbx").exists())
        self.run_container.assert_not_called()

    def test_no_config_starts_fresh_ubuntu_despite_conflicting_defaults(self):
        self.assertEqual(self.cli("--no-config", "ubuntu", "-w", self.workspace), 0)
        self.share_settings("default_image: codex")
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        first, resumed = self.sandbox_boots()
        self.assertNotEqual(resumed, first)
        self.assertEqual(len(self.calls("workspace-provision")), 2)

    def test_separator_keeps_management_argument_parsing(self):
        name = self.create_idle_vm()
        self.assertEqual(self.cli("stop", "--", name), 0)
        self.run_container.reset_mock()
        for args in [("ls",), ("ps",), ("stop", name), ("rm", name), ("images",), ("build", "ubuntu")]:
            with self.subTest(args=args):
                with self.assertRaises(SystemExit) as failure:
                    self.cli(*args, "--", "extra")
                self.assertEqual(failure.exception.code, 2)
        self.run_container.assert_not_called()

    def test_management_works_with_broken_defaults(self):
        name = self.create_idle_vm()
        config = self.home / ".sbx/config.yaml"
        config.write_text("private-marker: [")
        config.chmod(0o600)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "recovery", 0, "stale-trust")
        self.assertNotIn("private-marker", self.output.getvalue() + self.errors.getvalue())
        self.assertEqual(self.cli("stop", name), 0)
        self.assertFalse(self.root(-1).exists())
        config.unlink()

    def legacy_disk(self, profile):
        def digest(value):
            return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()

        name = self.create_idle_vm()
        self.disk().unlink()
        state = self.home / ".sbx/state"
        index = state / "workspaces" / f"{name}.json"
        source = state / "workspaces" / (json.loads(index.read_text())["key"] + ".json")
        saved = json.loads(source.read_text())
        slot, = saved["slots"].values()
        current = saved["instance"] | slot
        disk = self.root(-1)
        instance = {key: current[key] for key in ("id", "token", "device", "inode", "generation")}
        # Reproduce the old on-disk format and label contract, independent of the new key.
        project = {"image": "ubuntu", "workspace": str(self.workspace), "access": "rw", "profile": profile}
        instance["project"] = project
        if profile is not None:
            instance["base"] = current["base"]
            instance["trust"] = sha256(profile.encode() + b"\0root.crt\0" + CA).hexdigest()
            # Profile variants bound the ordinary image and profile fingerprint to recipe version 1.
            base = current["base"]["identity"]
            fields = ("ubuntu", base["index"], base["manifest"], "linux/arm64", instance["trust"], "1")
            variant = sha256("\0".join(fields).encode()).hexdigest()
            generation = instance["generation"]
            old_stage = generation["stage"]
            stage = f"sbx/sbx-trust:{variant}-{old_stage.rsplit('-', 1)[1]}"
            generation["stage"] = stage
            mapping, = state.glob("images/trust-*.json")
            mapping.rename(state / "images" / f"trust-{variant}.json").write_text(json.dumps(generation))
            tag = self.home / ("tag-" + old_stage.replace("/", "-"))
            image_row = json.loads(tag.read_text())
            image_row["configuration"]["name"] = "docker.io/" + stage
            tag.rename(self.home / ("tag-" + stage.replace("/", "-"))).write_text(json.dumps(image_row))
        key = "project-" + digest(project)
        record = {"instance": instance, "intent": None, "sessions": []}
        record["checksum"] = digest({key: record})
        (state / "locks" / f"{source.stem}.lock").rename(state / "locks" / f"{key}.lock")
        target = source.rename(state / "workspaces" / f"{key}.json")
        target.write_text(json.dumps(record))
        index.write_text(json.dumps({"key": key, "token": instance["token"]}))
        return name, {file: file.read_bytes() for file in (target, index, disk)}

    def create_current_disk_for_inventory(self, files, *, bare=False):
        # Inventory can report valid disks alongside invalid records, but launch requires a verified set.
        with ExitStack() as restore:
            for path in files:
                saved = path.rename(self.home / path.name)
                restore.callback(saved.rename, path)
            self.create_idle_vm()
            if bare:
                other = self.home / "bare"
                other.mkdir()
                with patch.object(self, "workspace", other):
                    self.create_idle_vm("--no-config")

    def test_legacy_null_profile_is_never_repurposed(self):
        legacy, files = self.legacy_disk(None)
        for flags in ((), ("--no-config",)):
            with self.assertRaisesRegex(SystemExit, "unsupported"):
                self.cli(*flags, "-w", self.workspace)
        self.create_current_disk_for_inventory(files, bare=True)
        self.assertEqual(len({name for _, name in self.calls("start")}), 3)
        self.assertEqual(self.cli("ls", "--format", "json"), 1)
        self.assertIn("unsupported", self.errors.getvalue())
        self.assertNotIn(legacy, self.output.getvalue())
        self.assertIn(self.sandbox(1), [row["id"] for row in json.loads(self.output.getvalue())])
        self.assertEqual(self.cli("ls", self.sandbox(1), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(1), "recovery", 0)
        self.assertEqual(self.cli("ls", self.sandbox(2), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(2), "recovery", 0, trust="bare", workspace=self.home / "bare")
        for args in (("stop", legacy), ("stop", "-f", legacy)):
            with self.assertRaisesRegex(SystemExit, "unsupported"):
                self.cli(*args)
        self.assertEqual({file: file.read_bytes() for file in files}, files)

    def test_no_config_starts_a_fresh_environment_even_without_eligible_roots(self):
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace, "--no-config"), 0)
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        (self.home / ".sbx/config.yaml").touch(mode=0o600)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        integrated, plain, resumed, blank = [r["slot"] for _, r in self.calls("ensure")]
        self.assertEqual(len({integrated, plain, resumed, blank}), 4)
        self.assertEqual(len(self.calls("workspace-provision")), 4)
        self.assertEqual(len(self.calls("build")), 1)
        self.assert_retired(4)

    def test_integrated_disk_uses_host_variant_and_no_config_selects_ordinary(self):
        self.enable_roots()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        base, variant = self.calls("build")
        ordinary, second, third = self.calls("workspace-provision")
        self.assertEqual([request[1]["generation"] for request in (second, third)], [ordinary[1]["generation"]] * 2)
        self.assertEqual(ordinary[1]["generation"]["stage"], base[base.index("--tag") + 1])
        trusted = self.home / ("tag-" + variant[variant.index("--tag") + 1].replace("/", "-"))
        workloads = [r for _, r in self.calls("ensure")]
        trusted_index = json.loads(trusted.read_text())["configuration"]["descriptor"]["digest"]
        self.assertEqual([r["identity"]["index"] for r in workloads],
                         [trusted_index, ordinary[1]["generation"]["identity"]["index"], trusted_index])
        first, other, resumed = [r["slot"] for r in workloads]
        self.assertNotEqual(first, other)
        self.assertEqual(len({first, other, resumed}), 3)
        for record in self.state.rglob("*.json"):
            self.assertNotIn(b"CERTIFICATE", record.read_bytes())

    def test_trusted_disk_verifies_its_own_stage_not_a_newer_build(self):
        self.enable_roots()
        config = self.home / ".sbx/config.yaml"
        config.write_text("default_image: codex")
        config.chmod(0o600)
        self.hold_guest()
        create, = self.calls("workspace-provision")
        alias = self.home / "link"
        alias.symlink_to(self.workspace)
        # A cache hit leaves the ordinary generation unchanged; only the variant can cause the notice.
        latest = self.home / "tag-sbx-codex:latest"
        original = latest.read_bytes()

        def cached_agent(stage, number):
            if not stage.startswith("sbx/codex:"):
                return image(stage, number)
            row = json.loads(original)
            row["configuration"]["name"] = "docker.io/" + stage
            return row

        with patch("workspace_runtime.image", side_effect=cached_agent):
            self.assertEqual(self.cli("build", "codex"), 0)
        self.assertEqual(latest.read_bytes(), original)
        name = self.sandbox()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1, "update", image="codex")
        with self.assertRaisesRegex(SystemExit, "generation"):
            self.cli("codex", "-w", alias)
        self.assertEqual(self.cli("build", "codex", "--no-config"), 0)
        with self.assertRaisesRegex(SystemExit, "generation"):
            self.cli("-w", self.workspace)
        original_variant = self.calls("ensure")[0][1]["identity"]["index"]
        stage, = [tag for tag in self.home.glob("tag-sbx-sbx-trust:*")
                  if json.loads(tag.read_text())["configuration"]["descriptor"]["digest"] == original_variant]
        row = json.loads(stage.read_text())
        row["variants"][0]["digest"] = "sha256:" + "9" * 64
        stage.write_text(json.dumps(row))
        with self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("build")), 7)
        self.assertEqual(self.calls("workspace-provision"), [create])
        self.assertEqual(len(self.calls("release")), 1)
        self.assertFalse(self.calls("stop", "delete"))

    def assert_stale_trust(self, name):
        with self.assertRaises(SystemExit) as failure:
            self.cli("-w", self.workspace)
        message = self.errors.getvalue() + str(failure.exception)
        self.assertIn(name, message)
        self.assertIn("Workspace", message)
        self.assertNotIn("private-marker", message)

    def test_disabled_and_empty_snapshots_each_block_trust_changes(self):
        config = self.home / ".sbx/config.yaml"
        roots = self.enable_roots()
        roots.write_bytes(b"")
        config.touch(mode=0o600)
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                config.write_text(f"trust_host_cas: {str(enabled).lower()}")
                name = self.create_idle_vm()
                before = self.calls("build", "workspace-create", "create", "start", "exec", "stop", "delete")
                config.write_text(f"trust_host_cas: {str(not enabled).lower()}")
                self.assert_stale_trust(name)
                self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
                self.assert_inventory_row(name, "recovery", 0, "stale-trust", trust="host" if enabled else "off")
                roots.write_bytes(CA)
                self.assert_stale_trust(name)
                if enabled:
                    config.write_text("trust_host_cas: true")
                    self.assert_stale_trust(name)
                roots.write_bytes(b"")
                self.assertEqual(self.calls("build", "workspace-create", "create", "start", "exec", "stop", "delete"), before)
                self.assertEqual(self.cli("stop", name), 0)

    def test_changed_trust_rejects_existing_workspace_without_rebuild_or_replacement(self):
        anchor = self.enable_roots()
        name = self.create_idle_vm()
        before = self.calls("build", "workspace-create", "create", "start", "exec", "stop", "delete")
        for snapshot in (OTHER_CA, b""):
            anchor.write_bytes(snapshot)
            self.assert_stale_trust(name)
        anchor.write_bytes(CA)
        config = self.home / ".sbx/config.yaml"
        config.touch(mode=0o600)
        config.write_text("trust_host_cas: false")
        self.assert_stale_trust(name)
        self.assertEqual(self.calls("build", "workspace-create", "create", "start", "exec", "stop", "delete"), before)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])

    def test_inventory_uses_each_recorded_workspace_trust_without_importing_process_values(self):
        self.share_settings("trust_host_cas: false")
        project = self.write_project_config("trust_host_cas: true")
        other = self.home / "other"
        other.mkdir()
        for workspace in (self.workspace, other):
            with patch.object(self, "workspace", workspace):
                self.create_idle_vm()
        enabled, disabled = self.sandbox_boots()
        (other / ".sbx").rmdir()
        os.environ.pop("MISSING_IMPORT", None)
        project.write_text("trust_host_cas: true\nenv: [MISSING_IMPORT]")
        with chdir(other):
            self.assertEqual(self.cli("ls", enabled, "--format", "json"), 0)
        self.assert_inventory_row(enabled, "recovery", 0)
        self.assertEqual(self.cli("ls", disabled, "--format", "json"), 0)
        self.assert_inventory_row(disabled, "recovery", 0, trust="off", workspace=other)
        self.assertFalse((other / ".sbx").exists())
        project.write_text("trust_host_cas: false")
        self.assert_stale_trust(enabled)
        self.assertEqual(self.cli("ls", enabled, "--format", "json"), 0)
        self.assert_inventory_row(enabled, "recovery", 0, "stale-trust")
        self.assertEqual(self.cli("ls", disabled, "--format", "json"), 0)
        self.assert_inventory_row(disabled, "recovery", 0, trust="off", workspace=other)

    def test_inventory_marks_unverifiable_workspace_trust_without_blocking_management(self):
        configured = self.create_idle_vm()
        other = self.home / "bare"
        other.mkdir()
        with patch.object(self, "workspace", other):
            bare = self.create_idle_vm("--no-config")

        def check_inventory():
            self.assertEqual(self.cli("ls", configured, "--format", "json"), 0)
            self.assert_inventory_row(configured, "recovery", 0, "stale-trust")
            self.assertEqual(self.cli("ls", bare, "--format", "json"), 0)
            self.assert_inventory_row(bare, "recovery", 0, trust="bare", workspace=other)
            self.assertNotIn("private-marker", self.output.getvalue() + self.errors.getvalue())

        config = self.write_project_config("env: [private-marker]")
        check_inventory()
        config.unlink()
        config.symlink_to(self.share_settings("trust_host_cas: true"))
        check_inventory()
        self.workspace.rename(self.home / "moved")
        check_inventory()
        self.workspace.mkdir()
        self.write_project_config("trust_host_cas: true")
        check_inventory()
        self.assertEqual(self.cli("stop", configured), 0)

    def test_inventory_keeps_verified_rows_when_update_metadata_is_invalid(self):
        self.enable_roots()
        self.create_idle_vm()
        other = self.home / "other"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm("codex", "--no-config")
        self.assertEqual(self.cli("build", "codex", "--no-config"), 0)

        state = self.home / ".sbx/state"
        variant, = state.glob("images/trust-*.json")
        for path in (state / "images" / "image-ubuntu.json", variant):
            original = path.read_bytes()
            path.write_text("private-marker")
            with self.subTest(record=path.name):
                self.run_container.reset_mock()
                self.assertEqual(self.cli("ls", "--format", "json"), 0)
                self.assertCountEqual([row["id"] for row in json.loads(self.output.getvalue())],
                                      [self.sandbox(), self.sandbox(1)])
                self.assertNotIn("host-cas", [call.args[0][1] for call in self.run_container.call_args_list])
                self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 1)
                self.assertIn(path.stem, self.errors.getvalue())
                self.assertNotIn("private-marker", self.output.getvalue() + self.errors.getvalue())
                self.assert_inventory_row(self.sandbox(), "recovery", 0)
                self.assertEqual(self.cli("ls", self.sandbox(1), "--format", "json"), 0)
                self.assert_inventory_row(self.sandbox(1), "recovery", 0, "update", image="codex",
                                          trust="bare", workspace=other)
            path.write_bytes(original)

    def test_trust_inventory_compares_against_ordinary_base_independently_of_trust(self):
        anchor = self.enable_roots()
        self.hold_guest()
        name = self.sandbox()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1)
        self.assertEqual(self.cli("build", "ubuntu", "--no-config"), 0)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1, "update")
        with self.assertRaisesRegex(SystemExit, "generation"):
            self.cli("-w", self.workspace)
        self.assert_boots(1, retired=0)
        self.assertEqual(len(self.calls("build")), 4)
        anchor.write_bytes(OTHER_CA)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1, "update", "stale-trust")
        table = self.terminal_inventory(target=name)
        lines = [line.split() for line in table.plain.splitlines() if line.strip()]
        self.assertIn(["ID", name[6:18]], lines)
        self.assertIn(["STATE", "running"], lines)
        self.assertIn(["PROCESSES", "1"], lines)
        self.assertIn(["ENVIRONMENT", "IMAGE", "SOURCE", "MODE", "TRUST", "PROCESSES", "NOTES"], lines)
        self.assertIn([self.calls("ensure")[0][1]["slot"][:12], "ubuntu", "builtin", "shared", "host", "1",
                       "stale-trust", "update"], lines)
        for width in (80, 48, 32):
            with self.subTest(width=width):
                table = self.terminal_inventory(width, target=name)
                self.assert_color(table, "stale-trust", "red")
                self.assert_color(table, "update", "yellow")

    def test_long_inventory_values_keep_headers_and_notices_intact(self):
        image = "q" * 63
        anchor = self.enable_roots()
        extra = self.home / ("z" * 63)
        extra.mkdir()
        with patch.object(self, "workspace", extra):
            self.create_idle_vm()
        recipe = self.home / ".sbx/images" / image / "Containerfile"
        recipe.parent.mkdir(parents=True)
        recipe.write_text('FROM ubuntu:24.04\nUSER sandbox\nCMD ["/bin/bash"]\n')
        workspace = self.workspace.rename(self.home / ("한글" * 32))
        self.assertEqual(self.cli("build", image), 0)
        with patch.object(self, "workspace", workspace):
            self.create_idle_vm(image)
        short = self.sandbox(-1)[6:18]
        for has_notes in (False, True):
            if has_notes:
                self.assertEqual(self.cli("build", image, "--no-config"), 0)
                anchor.write_bytes(OTHER_CA)
            for width in (59, 62, 72, 73, 80):
                with self.subTest(width=width, has_notes=has_notes):
                    text = self.terminal_inventory(width, target=short).plain
                    self.assertLessEqual(max(map(cell_len, text.splitlines())), width)
                    for word in (short, "ID", "IMAGE", "TRUST", "STATE", "PROCESSES", "WORKSPACE"):
                        self.assertIn(word, text.split())
                    if has_notes:
                        for word in ("NOTES", "stale-trust", "update"):
                            self.assertIn(word, text.split())
                    self.assertEqual((text.count("q"), text.count("한")), (63, 32))
                    summary = self.terminal_inventory(width).plain
                    self.assertEqual((summary.count("z"), summary.count("한")), (63, 32))

    def test_named_legacy_disks_are_never_adopted_even_without_host_access(self):
        self.enable_roots()
        legacy, files = self.legacy_disk("none")
        with self.assertRaisesRegex(SystemExit, "unsupported"):
            self.cli("-w", self.workspace)
        self.create_current_disk_for_inventory(files)
        self.assertNotEqual(legacy, self.sandbox(-1))
        with patch("shutil.which", side_effect=lambda name: None if name == "sbx-builder" else f"/fake/{name}"):
            self.assertEqual(self.cli("ls", "--format", "json"), 1)
            self.assertIn("unsupported", self.errors.getvalue())
            self.assertIn(self.sandbox(-1), [row["id"] for row in json.loads(self.output.getvalue())])
            self.assertEqual(self.cli("ls", self.sandbox(-1), "--format", "json"), 0)
            self.assert_inventory_row(self.sandbox(-1), "recovery", 0, "stale-trust")
            for args in (("stop", legacy), ("stop", "-f", legacy)):
                with self.assertRaisesRegex(SystemExit, "unsupported"):
                    self.cli(*args)
        self.assertEqual({file: file.read_bytes() for file in files}, files)

    def test_unavailable_host_cas_identify_active_workspace_before_runtime(self):
        anchor = self.enable_roots()
        self.create_idle_vm()
        name = self.sandbox()
        self.run_container.reset_mock()
        with patch("shutil.which", side_effect=lambda name: None if name == "sbx-builder" else f"/fake/{name}"):
            self.assert_stale_trust(name)
        self.run_container.assert_not_called()
        anchor.write_bytes(b"private-marker")
        self.assert_stale_trust(name)
        self.assertEqual([call.args[0][1:] for call in self.run_container.call_args_list], [["host-cas"]])

    def test_trust_drift_during_start_rolls_back_only_the_unlaunched_process(self):
        anchor = self.enable_roots()

        def change_at_start(args):
            if args[0] == "start":
                anchor.write_bytes(OTHER_CA)

        self.container.before = change_at_start
        with self.assertRaises(SystemExit) as failure:
            self.cli("-w", self.workspace)
        name = self.sandbox()
        self.assertIn(name, str(failure.exception))
        self.assertFalse(self.calls("exec"))
        self.assert_retired(1)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])
        self.assertFalse(self.root().exists())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)

    def test_running_environment_does_not_replace_a_missing_user_image_record(self):
        self.build_studio(["/bin/bash"])
        peer = self.process("studio", "-w", self.workspace, WAIT="guest")
        marker = self.wait_for(peer, "guest")
        (self.home / ".sbx/state/images/image-studio.json").unlink()
        self.run_container.reset_mock()
        with self.assertRaises(SystemExit) as rejected:
            self.cli("studio", "-w", self.workspace)
        self.assertIn("sbx build studio", self.errors.getvalue() + str(rejected.exception))
        self.run_container.assert_not_called()
        self.assertEqual(len(self.calls("prepare")), 1)
        self.assertFalse(self.calls("clean", "retire", "stop"))
        marker.unlink()
        self.finish(peer, 0)

    def test_user_variant_requires_exact_build_for_each_new_workspace(self):
        self.enable_roots()
        recipe = self.home / ".sbx/images/studio/Containerfile"
        recipe.parent.mkdir(parents=True)
        recipe.write_text('FROM ubuntu:24.04\nUSER sandbox\nCMD ["/bin/bash", "--noprofile"]\n')
        args = ("studio", "-w", self.workspace)
        for count in (0, 1):
            if count:
                self.assertEqual(self.cli("build", "studio", "--no-config"), 0)
            with self.assertRaises(SystemExit) as missing:
                self.cli(*args)
            self.assertRegex(self.errors.getvalue() + str(missing.exception), "`sbx build studio`")
            if not count:
                self.run_container.assert_not_called()
            else:
                self.assertEqual(len(self.calls("build")), 1)
                self.assertEqual(self.calls("workspace-create", "create"), [])
        self.assertEqual(self.cli("build", "studio"), 0)
        self.assertEqual(self.cli(*args), 0)
        recipe.unlink()
        (self.home / ".sbx/state/images/image-studio.json").unlink()
        with self.assertRaises(SystemExit):
            self.cli(*args)
        self.assertEqual(len(self.calls("build", "workspace-provision")), 5)
        self.assertEqual([cmd for _, cmd in self.container.guest_commands], [["/bin/bash", "--noprofile"]])

    def test_variant_build_releases_the_project_lock_but_create_and_last_stop_hold_it(self):
        self.enable_roots()
        observed = []

        def contend(args):
            if args[0] not in ("build", "workspace-create", "stop"):
                return
            lock, = (self.home / ".sbx/state").glob("locks/project-*.lock")
            with lock.open() as competitor:
                if args[0] == "build":
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            observed.append(args[0])

        self.container.before = contend
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(observed, ["build", "build", "workspace-create", "stop"])

    def test_competing_creator_rechecks_trusted_disk_before_preparing_another_variant(self):
        self.enable_roots()
        images = self.home / ".sbx/state/locks/images.lock"
        flock = fcntl.flock
        won = False

        def competing_launch(fd, operation):
            nonlocal won
            if not won and images.exists() and os.path.samefile(fd, images):
                won = True
                self.assertEqual(self.cli("-w", self.workspace), 0)
                self.assertEqual(self.cli("build", "ubuntu", "--no-config"), 0)
            return flock(fd, operation)

        with patch("fcntl.flock", side_effect=competing_launch):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertTrue(won)
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        self.assertEqual(len(self.calls("build")), 4)
        self.assert_boots(2)

    def test_trust_loss_during_join_keeps_running_peer_and_exact_id_management(self):
        anchor = self.enable_roots()
        first = self.process("-w", self.workspace, WAIT="exec", NAME="first")
        marker = self.wait_for(first, "first")
        name = self.sandbox()

        def lose_trust(args):
            if args[0] == "workspace-verify" and "workload" in args[1]:
                anchor.unlink(missing_ok=True)

        self.container.before = lose_trust
        self.assert_stale_trust(name)
        self.assert_single_guest()
        self.assertEqual(self.calls("stop", "delete"), [])
        self.share_settings("private-marker: [")
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1, "stale-trust")
        self.assertNotIn("private-marker", self.output.getvalue() + self.errors.getvalue())
        marker.unlink()
        self.finish(first, 0)
        self.assert_retired(1)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])
        for target in ("sbx-" + "a" * 32, "sbx-p-" + "b" * 32):
            with self.assertRaises(SystemExit):
                self.cli("stop", target)
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", name)
        self.assertFalse(self.root(-1).exists())

    def test_trust_binding_lost_during_persistent_create_blocks_start(self):
        self.enable_roots()

        def lose_binding(args):
            if args[0] == "workspace-create":
                record, = (self.home / ".sbx/state").glob("images/trust-*.json")
                record.unlink()

        self.container.before = lose_binding
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)
        self.assertFalse(self.calls("start", "exec"))
        self.assertFalse(self.root().exists())

    def test_help_explains_workspace_lifetime_and_management(self):
        with self.assertRaises(SystemExit):
            self.cli("--help")
        help_text = " ".join(self.output.getvalue().split())
        for phrase in (
            "default", "ubuntu", "discard", "writable",
            "known_hosts", "skills", "read-only", "--no-config", "SSH agent",
            "managed Ubuntu", "sbx ls", "short IDs", "sbx ps [ID]",
            "sbx stop ID --force",
            "-f", "launcher loss", "sbx stop [ID]",
            "--forward PORT", "--reverse PORT", "host.sbx", "127.0.0.1", "any local client can connect",
            "until the Workspace stops", "inherit", "replace", "network changes", "restart", "continue", "cancel",
            "end all Processes", "unsaved", "repeat", "[y/N]",
            "credentials", "Environment", "Process", "localhost", "config mode",
            "approval", "each Workspace start",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, help_text)
        self.assertRegex(help_text, r"(?i)(other|all) Workspaces.*(different|mismatched) sbx version.*(stop|shutdown)")
        self.assertNotIn("session", help_text.lower())
        self.assertRegex(help_text, r"(?<!~/)\.sbx/config\.yaml")
        self.assertRegex(help_text, r"(?i)loosen outbound .*without separate approval")
        self.assertRegex(help_text, r"\bshare:.*read-only.*writable: true")
        with self.subTest(policy="replacement"):
            self.assertRegex(help_text, r"(?i)share:.*replac.*file.*approv.*restart.*between runs")
        self.assertRegex(help_text, r"(?i)mount and network changes.*continue.*only.*access")
        self.assertNotRegex(help_text, r"(?i)\b(?:VMs?|containers?|snapshots?|disks?)\b|sbx rm|retained")
        self.assertRegex(help_text, r"(?i)same Image.*share an Environment.*last Process.*discard")
        self.assertRegex(help_text, r"(?i)last Environment.*Workspace.*stop")
        self.assertRegex(help_text, r"(?i)writable: true.*Mac files.*credentials")
        self.assertRegex(help_text, r"(?i)project.*shares.*approval.*each Workspace start")
        self.assertIn("/workspace/.sbx", help_text)
        self.assertNotIn("guest can edit this file", help_text)
        self.assertRegex(help_text, r"(?i)workspace.*override.*Mac defaults")
        for access in ("environment variables", "SSH agent", "Claude settings", "history"):
            self.assertIn(access, help_text)

    def test_management_help_explains_short_ids_and_retired_collisions(self):
        for verb in ("ls", "ps", "stop"):
            with self.subTest(verb=verb):
                with self.assertRaises(SystemExit) as exit_status:
                    self.cli(verb, "--help")
                self.assertEqual(exit_status.exception.code, 0)
                help_text = " ".join(self.output.getvalue().split())
                self.assertNotRegex(help_text, r"(?i)\b(?:VMs?|containers?|snapshots?|disks?)\b")
                if verb == "ls":
                    for phrase in ("--running", "--quiet", "--format", "Environments", "ports", "unknown"):
                        self.assertIn(phrase, help_text)
                if verb == "ps":
                    for phrase in ("--image IMAGE", "--quiet", "--format", "Process IDs", "TTY", "lost", "unknown"):
                        self.assertIn(phrase, help_text)
                if verb == "stop":
                    for phrase in ("-f", "--force", "descendants", "recover", "discard", "--workspace"):
                        self.assertIn(phrase, help_text)
                for phrase in ("12 lowercase hexadecimal", "sbx-p-", "used", "full ID"):
                    self.assertIn(phrase, help_text)
        self.run_container.assert_not_called()

    def test_ls_table_shows_runtime_version_after_state_at_each_width(self):
        self.hold_guest()
        for version in ("10.20.30", None):
            self.set_run_version(version)
            expected = version or "?"
            for width in (120, 60, 32):
                for target in (None, self.sandbox()):
                    with self.subTest(width=width, target=target, version=version):
                        lines = self.terminal_inventory(width, target=target).plain.splitlines()
                        if "STATE" in lines[0].split():
                            self.assertEqual(lines[0].split()[1:3], ["STATE", "VERSION"])
                            self.assertEqual(lines[1].split()[1:3], ["running", expected])
                        else:
                            self.assertEqual(lines[1].split(), ["STATE", "running"])
                            self.assertEqual(lines[2].split(), ["VERSION", expected])

    def test_ls_table_preserves_literal_paths_and_copyable_ids(self):
        workspace = self.workspace.rename(self.home / "한 글 [red]x\x1b[2J\n\t\u202e-end")
        with patch.object(self, "workspace", workspace):
            self.hold_guest()
        name = self.sandbox()
        with patch.dict(os.environ, FORCE_COLOR="1", COLUMNS="48"):
            self.assertEqual(self.cli("ls"), 0)
        redirected = self.output.getvalue().splitlines()
        table = self.terminal_inventory()
        header, row = table.plain.splitlines()
        self.assertEqual(header.split(), "ID STATE VERSION CPUS MEMORY ENVIRONMENTS PROCESSES UPTIME WORKSPACE".split())
        self.assertTrue(table.get_style_at_offset(Console(), header.index("ID")).bold)
        fields = row.rstrip().split(maxsplit=8)
        self.assertEqual(fields[:2], [name[6:18], "running"])
        self.assertEqual(fields[5:7], ["1", "1"])
        self.assertEqual(fields[-1], r"~/한 글 [red]x\x1b[2J\n\t\u202e-end")
        self.assertEqual([line.split() for line in redirected], [header.split(), row.split()])
        self.assert_color(table, "running", "green")
        self.assertTrue(row.isprintable())
        self.terminal_inventory(NO_COLOR="", FORCE_COLOR="1")
        self.assertEqual(self.output.getvalue().splitlines(), [header, row])
        for width in (40, 42, 64, 68):
            self.assertIn("PROCESSES", self.terminal_inventory(width).plain.split())
        compact = self.terminal_inventory(76).plain.splitlines()
        self.assertEqual(compact[0].split(), ["ID", "STATE", "VERSION", "ENVIRONMENTS", "PROCESSES", "WORKSPACE"])
        self.assertIn(name[6:18], compact[1].split())

    def test_empty_inventory_and_invalid_requests_do_not_prepare_container(self):
        self.assertEqual(self.cli("ls"), 0)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.output.getvalue().splitlines(), [])
        name = "sbx-p-" + "a" * 32
        for args in (("ls", "."), ("ls", "--stopped"), ("rm", "012345abcdef"), ("stop", "prefix"), ("rm", "../id"),
                     ("rm", "-f", name), ("stop", "--fo", name), ("ubuntu", ".", "."),
                     ("stop", "--unknown", name, "--force"), ("rm", "--force", name), ("stop", name, "--for")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.cli(*args)
            self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()

    def test_interrupted_create_reserves_generation_before_request_and_blocks_retry(self):
        def interrupt(args):
            if args[0] == "workspace-create":
                raise SystemExit(143)

        self.container.before = interrupt
        with self.assertRaises(SystemExit) as error:
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(error.exception.code, 143)
        build, create = self.calls("build", "workspace-create", "create")
        request = create[1]
        self.assertEqual(request["generation"]["stage"], build[build.index("--tag") + 1])
        self.assertEqual(request["workspace"], str(self.workspace))
        self.assertEqual(request["mounts"], [])
        self.assertFalse(request["ssh"])
        self.assertEqual(self.run_container.call_args.args[0], [Path("/fake/sbx-runtime"), "workspace-create"])
        instance = request["sandbox"]
        self.assertEqual(self.cli("ls", instance, "--format", "json"), 0)
        self.assert_inventory_row(instance, "unresolved-create", None)
        for width in (80, 64, 48):
            with self.subTest(width=width):
                table = self.terminal_inventory(width)
                self.assert_color(table, "unresolved-create", "yellow")
                self.assertIn("?", table.plain.split())
        with self.assertRaisesRegex(SystemExit, "create"):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(self.calls("workspace-create", "create", "start", "delete"), [create])

    def test_persistent_user_image_requires_explicit_build_before_runtime(self):
        with self.assertRaises(SystemExit):
            self.cli("studio", "-w", self.workspace)
        self.assertIn("`sbx build studio`", self.errors.getvalue())
        self.run_container.assert_not_called()

    def build_studio(self, command):
        recipe = self.home / ".sbx/images/studio/Containerfile"
        for directory in (self.home / ".sbx", recipe.parent.parent, recipe.parent):
            directory.mkdir(mode=0o700, exist_ok=True)
        recipe.write_text(f"FROM ubuntu:24.04\nUSER sandbox\nCMD {json.dumps(command)}\n")
        recipe.chmod(0o600)
        self.container.studio_command = command
        self.assertEqual(self.cli("build", "studio", "--no-config"), 0)
        return recipe

    def assert_no_leases(self):
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])

    def share_file(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private-marker")
        return path

    def assert_share_flags(self, create, *, files=(), directories=()):
        request = create[1]
        self.assertEqual(request["workspace"], str(self.workspace))
        self.assertFalse(request["ssh"])
        self.assertCountEqual(request["mounts"], [
            {"source": str(self.home / path), "destination": "/home/sandbox/" + path,
             "kind": kind, "writable": False}
            for kind, paths in (("file", files), ("directory", directories)) for path in paths
        ])

    def test_share_defaults_follow_the_image_command(self):
        known = ".ssh/known_hosts"
        for path in (known, ".ssh/id_ed25519", ".claude/CLAUDE.md", ".claude/settings.json", ".claude/rules/style.md",
                     ".claude/agents/test.md", ".claude/skills/write/SKILL.md", ".claude/.credentials.json",
                     ".codex/AGENTS.md", ".agents/skills/lint/SKILL.md", ".codex/auth.json"):
            self.share_file(path)
        self.build_studio(["/opt/tools/claude"])
        claude_files = [known, ".claude/CLAUDE.md"]
        claude_directories = [".claude/rules", ".claude/agents", ".claude/skills/write"]
        for image, files, directories in (
            ("ubuntu", [known], []),
            ("claude", claude_files, claude_directories),
            ("studio", claude_files, claude_directories),
            ("codex", [known, ".codex/AGENTS.md"], [".agents/skills/lint"]),
        ):
            with self.subTest(image=image):
                self.assertEqual(self.cli(image, "-w", self.workspace), 0)
                self.assert_share_flags(self.calls("workspace-create", "create")[-1], files=files, directories=directories)
                self.assertEqual(self.cli("--no-config", image, "-w", self.workspace), 0)
                self.assert_share_flags(self.calls("workspace-create", "create")[-1])
        self.assertFalse((self.home / ".claude/projects").exists())
        self.assert_process_values_private("private-marker")

    def share_settings(self, settings):
        path = self.home / ".sbx/config.yaml"
        path.parent.mkdir(exist_ok=True)
        path.write_text(settings)
        path.chmod(0o600)
        return path

    def test_share_missing_explicit_source_blocks_before_create(self):
        self.share_settings("claude: {settings: true}")
        with self.assertRaisesRegex(SystemExit, "claude.settings"):
            self.cli("claude", "-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec"))
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[0])

    def configure_share_file(self):
        source = self.share_file("index")
        self.container.set_image_layers(archive([]), archive([]))
        self.container.mount_modes["/mnt/index"] = b"8180"
        self.container.mountinfo = MOUNTINFO + b"52 47 0:29 /share/index /mnt/index ro,relatime - virtiofs virtiofs rw\n"
        return source

    def test_configured_share_yaml_inherits_replaces_and_clears_only_additional_mounts(self):
        source = self.configure_share_file()
        known = self.share_file(".ssh/known_hosts")
        entry = "{source: ~/index, target: /mnt/index}"
        host = self.share_settings(f"share: [{entry}]")
        self.write_project_config("env: []")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertCountEqual(self.calls("workspace-create")[-1][1]["mounts"], [
            {"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": False},
            {"source": str(known), "destination": "/home/sandbox/.ssh/known_hosts", "kind": "file", "writable": False},
        ])
        host.write_text(f"share: [~/missing, {entry}]")
        self.write_project_config(f"share: [{entry}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertIn({"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": False},
                      self.calls("workspace-create", "create")[-1][1]["mounts"])
        self.write_project_config("share: []")
        self.container.mountinfo = MOUNTINFO
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1], files=[".ssh/known_hosts"])

    def test_configured_share_yaml_shorthand_matches_expanded_mac_grant_on_ubuntu(self):
        source = self.share_file(".claude/statusline.sh")
        destination = "/home/sandbox/.claude/statusline.sh"
        self.container.set_image_layers(archive([]), archive([]))
        self.container.mount_modes[destination] = b"81c0"
        self.container.mountinfo += f"52 47 0:29 /share/script {destination} ro - virtiofs virtiofs rw\n".encode()
        self.share_settings(f"share: [{{source: {source}, target: {destination}}}]")
        self.write_project_config("share: [~/.claude/statusline.sh]")
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(self.calls("workspace-create")[-1][1]["mounts"], [
            {"source": str(source), "destination": destination, "kind": "file", "writable": False},
        ])

    def test_configured_share_yaml_validates_both_files_but_builds_and_bare_launch_skip_sources(self):
        host = self.share_settings("share: [~/missing]")
        self.write_project_config("share: [relative]")
        with patch("os.stat", wraps=os.stat) as lookup:
            self.assertEqual(self.cli("build", "ubuntu"), 0)
        self.assertFalse(any(str(call.args[0]) in ("missing", str(self.home / "missing"))
                             for call in lookup.call_args_list if call.args))
        self.assertFalse(self.calls("workspace-create", "create", "start"))
        self.assertNotIn("missing", str(self.calls("build")))
        for mac, project, diagnostic in (
            ("[~/missing]", "[relative]", ".sbx/config.yaml"),
            ("[{source: ~/x, writable: 1}]", "[]", "~/.sbx/config.yaml"),
        ):
            host.write_text(f"share: {mac}")
            self.write_project_config(f"share: {project}")
            with self.assertRaises(SystemExit):
                self.cli("-w", self.workspace)
            self.assertIn(diagnostic, self.errors.getvalue())
            self.assertIn("share 1", self.errors.getvalue())
        with self.assertRaises(SystemExit):
            self.cli("build", "ubuntu")
        self.write_project_config("share: null")
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1])

    def test_configured_share_project_requires_approval_for_each_start(self):
        self.configure_share_file()
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")
        for _ in range(3):
            for input_tty, error_tty in ((True, False), (False, True)):
                answer = io.StringIO("yes\n")
                answer.isatty = lambda: input_tty
                with patch("sys.stdin", answer), self.assertRaisesRegex(SystemExit, "project.*terminal"):
                    self.cli("-w", self.workspace, is_terminal=error_tty)
                self.assertEqual(answer.tell(), 0)
            before = self.calls("workspace-create", "create", "start", "network", "exec")
            for answer in ("", "\n", "n\n", "y"):
                with self.assertRaisesRegex(SystemExit, "cancelled"):
                    self.launch_with_answers([answer], is_first_start=True)
                self.assertIn("[y/N]", self.errors.getvalue())
            self.assertEqual(self.calls("workspace-create", "create", "start", "network", "exec"), before)
            self.assertEqual(self.launch_with_answers(["yes\n"], is_first_start=True), 0)
        self.assertEqual(len(self.calls("workspace-create", "create")), 3)
        self.assertEqual(len(self.calls("start")), 3)

    def assert_share_prompt(self, prompt, source, resolved, target, kind, access, *, replaced=False):
        self.assertEqual(prompt.count(target), 1, prompt)
        line = next(line for line in prompt.splitlines() if target in line)
        for detail in (json.dumps(source), json.dumps(str(resolved)), json.dumps(target), kind):
            self.assertIn(detail, line)
        self.assertEqual(set(re.findall(r"\bread-(?:only|write)\b", line)), {access}, line)
        self.assertEqual("replac" in line.lower(), replaced, line)

    def test_configured_share_project_combines_escaped_paths_and_ports_without_private_values(self):
        source = self.configure_share_file()
        link = self.home / 'my "link"'
        link.symlink_to(source)
        directory = self.share_file("output/data").parent
        self.container.mountinfo += b"53 47 0:30 /share /home/sandbox/output rw - virtiofs virtiofs rw\n"
        self.container.mount_modes["/home/sandbox/output"] = b"41ed"
        self.container.on_guest = lambda *args: 0
        self.write_project_config(
            'share:\n  - source: ~/' + link.name + '\n    target: /mnt/index\n'
            '  - source: ~/output\n    writable: true\nnetwork: {reverse: [9000]}\nenv: [MODE=private-marker]'
        )

        def approve():
            prompt = self.errors.getvalue()
            self.assertIn(str(self.workspace), prompt)
            self.assertIn(".sbx/config.yaml", prompt)
            self.assert_share_prompt(prompt, "~/" + link.name, source, "/mnt/index", "file", "read-only")
            self.assert_share_prompt(prompt, "~/output", directory, "/home/sandbox/output", "directory", "read-write")
            for term in ("guest", "Mac", "until the Workspace stops"):
                self.assertIn(term, prompt)
            self.assertRegex(prompt, "(?i)modify|overwrite|delete")
            self.assertRegex(prompt, "(?i)read.*copy|copy.*read")
            self.assertRegex(prompt, "(?i)reverse.*9000.*127.0.0.1")
            self.assertEqual(prompt.count("[y/N]"), 1)
            self.assertNotIn("private-marker", prompt)
            self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))
            return "y\n"

        answer = Mock(side_effect=approve)
        self.assertEqual(self.launch_with_answers([answer], is_first_start=True), 0)
        answer.assert_called_once()
        create, = self.calls("workspace-create", "create")
        self.assertCountEqual(create[1]["mounts"], [
            {"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": False},
            {"source": str(directory), "destination": "/home/sandbox/output", "kind": "directory", "writable": True},
        ])

    def test_configured_share_project_mac_approval_compares_verified_root_target_and_access(self):
        source = self.configure_share_file()
        (self.home / "alias").symlink_to(source)
        self.share_file("other")
        self.write_project_config("share: [{source: ~/alias, target: /mnt/index}]")
        for mac in ("{source: ~/index, target: /mnt/index, writable: true}", "{source: ~/index, target: /mnt/index}"):
            self.share_settings(f"share: [{mac}]")
            self.assertEqual(self.cli("-w", self.workspace), 0)
            self.assertEqual(self.calls("workspace-create")[-1][1]["mounts"], [
                {"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": False},
            ])
        for mac in ("{source: ~/other, target: /mnt/index}", "{source: ~/index, target: /mnt/other}",
                    "{source: ~/missing, target: /mnt/index}"):
            self.share_settings(f"share: [{mac}]")
            with self.subTest(mac=mac), self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["\n"], is_first_start=True)
        self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/index, target: /mnt/index, writable: true}]")
        self.container.mountinfo = self.container.mountinfo.replace(b"/mnt/index ro", b"/mnt/index rw")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"], is_first_start=True)
        self.assertIn("read-write", self.errors.getvalue())
        self.assertEqual(len(self.calls("workspace-create", "create")), 2)
        self.assertEqual(self.launch_with_answers(["y\n"], is_first_start=True), 0)
        self.assertEqual(self.calls("workspace-create", "create")[-1][1]["mounts"], [
            {"source": str(source), "destination": "/mnt/index", "kind": "file", "writable": True},
        ])

    def test_configured_share_confirmation_pins_source_and_link_routes(self):
        source = self.configure_share_file()
        selected = self.home / "selected"
        selected.symlink_to(source)
        self.write_project_config("share: [{source: ~/selected, target: /mnt/index}]")
        for path in (source, selected):
            def approve():
                path.rename(self.home / "old")
                if path == source:
                    path.touch()
                else:
                    path.symlink_to(source)
                return "yes\n"

            with self.subTest(path=path), self.assertRaisesRegex(SystemExit, "share.*changed"):
                self.launch_with_answers([approve], is_first_start=True)
            (self.home / "old").replace(path)
            self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))

    def test_configured_share_mac_authority_rechecked_during_prompt_and_admission(self):
        source = self.configure_share_file()
        alias = self.home / "mac"
        alias.symlink_to(source)
        self.share_file("other")
        self.share_settings("share: [{source: ~/mac, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]\nnetwork: {reverse: [9000]}")
        for phase in ("confirm", "list", "mountinfo"):
            def change(args):
                if args[0] == phase or phase == "mountinfo" and args[-1] == "/proc/self/mountinfo":
                    alias.rename(self.home / "previous")
                    alias.symlink_to(source if phase == "confirm" else "other")

            def approve():
                self.assertNotIn("/mnt/index", self.errors.getvalue())
                change(["confirm"])
                return "yes\n"

            self.container.before = change
            with self.subTest(phase=phase), self.assertRaisesRegex(SystemExit, "share.*changed"):
                self.launch_with_answers([approve], is_first_start=True)
            (self.home / "previous").replace(alias)
            self.assertFalse([call for call in self.calls("exec") if call[1] == "-it"])
            self.assertEqual(len(self.calls("start")), len(self.calls("delete")))
            self.assert_no_leases()
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)

    def test_configured_share_rechecks_mac_authority_after_final_stopped_inspect(self):
        source = self.configure_share_file()
        alias = self.home / "mac"
        alias.symlink_to(source)
        self.share_file("other")
        self.share_settings("share: [{source: ~/mac, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")

        def on_stopped_inspect(args):
            if args[0] == "inspect":
                self.assertEqual(json.loads(self.disk().read_text())["status"]["state"], "stopped")
                alias.unlink()
                alias.symlink_to("other")
                self.container.before = lambda args: None

        def on_inventory(args):
            if args[0] == "list" and self.calls("workspace-create", "create"):
                self.container.before = on_stopped_inspect

        self.container.before = on_inventory
        with self.assertRaisesRegex(SystemExit, "share.*changed"):
            self.cli("-w", self.workspace)
        self.assertTrue(alias.samefile(self.home / "other"))
        self.assertFalse(self.calls("start", "network", "exec"))
        self.assertEqual(len(self.calls("delete")), 1)

    def test_configured_share_mac_approval_cannot_depend_on_a_writable_peer_workspace(self):
        source = self.configure_share_file()
        links = self.home / "links"
        links.mkdir()
        (links / "mac").symlink_to(source)
        self.share_settings("share: [{source: ~/links/mac, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")

        def shared():
            return self.cli("-w", self.workspace)

        def workspace():
            return self.bare_workspace(links)

        self.launch_with_peer(workspace, shared)
        self.launch_with_peer(shared, workspace)

    def test_configured_share_join_checks_new_mac_link_routes_against_live_peers(self):
        source = self.configure_share_file()
        links = self.home / "links"
        links.mkdir()
        (links / "mac").symlink_to(source)
        (self.home / "safe").symlink_to(source)
        config = "share: [{source: ~/index, target: /mnt/index}]"
        host = self.share_settings(config)
        self.write_project_config(config)

        proof = self.container.mountinfo

        def join(*args):
            self.container.on_guest = None
            self.container.mountinfo = proof
            host.write_text(config.replace("~/index", "~/links/mac"))
            state = self.home / ".sbx/state"
            original = {path: path.read_bytes() for path in state.rglob("*.json")}
            before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
            with self.assertRaisesRegex(SystemExit, "overlap"):
                self.cli("-w", self.workspace)
            self.assertEqual({path: path.read_bytes() for path in state.rglob("*.json")}, original)
            self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
            host.write_text(config.replace("~/index", "~/safe"))
            self.assertEqual(self.cli("-w", self.workspace), 0)
            return 0

        def start_peer(*args):
            self.container.on_guest = join
            return self.bare_workspace(links)

        self.container.on_guest = start_peer
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.container.guest_commands), 3)
        self.assert_no_leases()

    def test_configured_share_mac_approval_cannot_cross_another_writable_source(self):
        self.configure_share_file()
        (self.home / "out").mkdir()
        (self.home / "mac").symlink_to("out/../index")
        self.container.mount_modes["/datasets"] = b"41ed"
        self.container.mountinfo += b"53 47 0:30 /share /datasets rw - virtiofs virtiofs rw\n"
        folder = "{source: ~/out, target: /datasets, writable: true}"
        self.share_settings(f"share: [{{source: ~/mac, target: /mnt/index}}, {folder}]")
        self.write_project_config(f"share: [{{source: ~/index, target: /mnt/index}}, {folder}]")
        with self.assertRaisesRegex(SystemExit, "overlap"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec"))

    def test_reordering_shares_needs_no_consent_but_replacing_paths_or_routes_does(self):
        source = self.configure_share_file()
        alias = self.home / "alias"
        alias.symlink_to(source)
        folder = self.home / "data"
        folder.mkdir()
        self.container.mountinfo += b"53 47 0:30 /share /datasets ro - virtiofs virtiofs rw\n"
        self.container.mount_modes["/datasets"] = b"41ed"
        file = "{source: ~/alias, target: /mnt/index}"
        directory = "{source: ~/data, target: /datasets}"
        config = self.share_settings(f"share: [{file}, {directory}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        config.write_text(f"share: [{directory}, {file}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)
        before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
        config.write_text(f"share: [{directory}, {file.replace('alias', 'index')}]")
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        config.write_text(f"share: [{directory}, {file}]")
        alias.rename(self.home / "original")
        alias.symlink_to(source)
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        (self.home / "original").replace(alias)
        folder.rename(self.home / "backup")
        folder.mkdir()
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        source.unlink()
        with self.assertRaisesRegex(SystemExit, "share"):
            self.cli("-w", self.workspace)
        self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
        self.assertFalse(self.root(-1).exists())

    def replace_shared_file(self):
        source = self.configure_share_file()
        self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        source.rename(self.home / "original")
        source.write_text("private-replacement")
        return source

    def test_source_review_is_private_scoped_to_the_original_directory_and_verified_on_read(self):
        self.replace_shared_file()
        baseline, = self.home.glob(".sbx/state/workspaces/sources-*.json")
        saved = baseline.read_bytes()
        for sensitive in (b"index", b"approval", b"sandbox", b"/mnt/"):
            self.assertNotIn(sensitive, saved)
        baseline.write_bytes(b"{}")
        with self.assertRaisesRegex(SystemExit, "source"):
            self.cli("-w", self.workspace)
        self.assert_boots(1)
        baseline.write_bytes(saved)
        self.workspace.rename(self.home / "old")
        self.workspace.mkdir()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)
        self.assertEqual(baseline.read_bytes(), saved)

    def test_share_replacement_mac_requires_visible_explicit_approval_even_on_reversal(self):
        source = self.replace_shared_file()
        project, = (self.home / ".sbx/state").glob("workspaces/sources-*.json")
        original = project.read_bytes()
        before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("-w", self.workspace)
        for answer in ("", "\n", "no\n", "yes"):
            with self.subTest(answer=answer), self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers([answer], is_first_start=True)
        self.assertEqual(project.read_bytes(), original)
        self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
        self.assert_no_leases()

        def approve():
            prompt = self.errors.getvalue()
            for detail in (str(self.workspace), "replac", "~/index", str(source), "read-only", "/mnt/index", "[y/N]"):
                self.assertIn(detail, prompt)
            self.assertNotIn("private-replacement", prompt)
            return "yes\n"

        def join(*args):
            self.container.on_guest = None
            self.assertEqual(self.cli("-w", self.workspace), 0)
            return 0

        self.container.on_guest = join
        for next_file in ("second", "original", None):
            answer = Mock(side_effect=approve)
            self.assertEqual(self.launch_with_answers([answer], is_first_start=True), 0)
            answer.assert_called_once()
            self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
            self.assertEqual(self.cli("-w", self.workspace), 0)
            if next_file:
                if next_file == "second":
                    self.share_file(next_file)
                (self.home / next_file).replace(source)
        self.assertEqual(len(self.calls("workspace-provision")), 7)
        self.assert_boots(7)
        self.assert_no_leases()

    def test_share_replacement_mac_is_not_a_project_request(self):
        self.replace_shared_file()
        with self.assertRaisesRegex(SystemExit, "terminal") as refused:
            self.cli("-w", self.workspace)
        self.assertNotIn("project", str(refused.exception))
        self.assertIn("replac", str(refused.exception))

    def test_share_replacement_batches_mac_and_project_files_with_ports_for_one_run(self):
        source = self.configure_share_file()
        (self.home / "alias").symlink_to(source)
        output = self.share_file("output/log")
        notes = self.share_file("notes")
        self.container.mount_modes.update({"/mnt/log": b"8180", "/references": b"8180"})
        self.container.mountinfo += (b"53 47 0:30 /share/log /mnt/log rw - virtiofs virtiofs rw\n"
                                     b"54 47 0:31 /share/notes /references ro - virtiofs virtiofs rw\n")
        host = self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/alias, target: /mnt/index}, "
                                  "{source: ~/output/log, target: /mnt/log, writable: true}, "
                                  "{source: ~/notes, target: /references}]\nnetwork: {reverse: [9000]}")
        self.assertEqual(self.launch_with_answers(["y\n"], is_first_start=True), 0)
        for path in (source, output):
            self.share_file("new").replace(path)

        def approve():
            prompt = self.errors.getvalue()
            self.assert_share_prompt(prompt, "~/alias", source, "/mnt/index", "file", "read-only", replaced=True)
            self.assert_share_prompt(prompt, "~/output/log", output, "/mnt/log", "file", "read-write", replaced=True)
            self.assert_share_prompt(prompt, "~/notes", notes, "/references", "file", "read-only")
            for detail in ("modify", "copy", "9000", "until the Workspace stops", ".sbx/config.yaml"):
                self.assertIn(detail, prompt)
            self.assertEqual(prompt.count("[y/N]"), 1, prompt)
            self.assertNotIn("private-marker", prompt)
            return "y\n"

        def join(*args):
            self.container.on_guest = None
            self.assertEqual(self.cli("-w", self.workspace), 0)
            host.unlink()
            with self.assertRaisesRegex(SystemExit, "share approval"):
                self.cli("-w", self.workspace)
            return 0

        self.container.on_guest = join
        answer = Mock(side_effect=approve)
        self.assertEqual(self.launch_with_answers([answer], is_first_start=True), 0)
        answer.assert_called_once()
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"])
        self.assertIn("/mnt/log", self.errors.getvalue())
        self.assertNotIn("replac", self.errors.getvalue())
        self.assertEqual(len(self.calls("start")), 2)
        self.assert_no_leases()

    def test_share_replacement_never_silently_approves_other_changes(self):
        index = self.configure_share_file()
        source = self.share_file("folder/data")
        alias = self.home / "link"
        alias.symlink_to(source)
        known = self.share_file(".ssh/known_hosts")
        config = self.share_settings("share: [{source: ~/link, target: /mnt/index}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")

        def refuse(*, requested="~/link", resolved=source, target="/mnt/index", kind="file"):
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["\n"])
            self.assert_share_prompt(self.errors.getvalue(), requested, resolved, target, kind, "read-only", replaced=True)

        # Keep the approved inode allocated so later replacements have distinct identities.
        self.enterContext(source.open("rb"))
        self.share_file("new").replace(source)
        source.chmod(0o666)
        with self.assertRaisesRegex(SystemExit, "share"):
            self.cli("-w", self.workspace)
        source.chmod(0o600)
        config.write_text(f"share: [{{source: {alias}, target: /mnt/index}}]")
        refuse(requested=str(alias))
        config.write_text("share: [{source: ~/link, target: /references}]")
        refuse(target="/references")
        config.write_text("share: [{source: ~/link, target: /mnt/index}]")
        alias.rename(self.home / "saved-link")
        alias.symlink_to(source)
        refuse()
        alias.unlink()
        alias.symlink_to(index)
        refuse(resolved=index)
        (self.home / "saved-link").replace(alias)
        source.parent.rename(self.home / "saved-folder")
        self.share_file("folder/data")
        refuse()
        source.unlink()
        source.parent.rmdir()
        (self.home / "saved-folder").rename(source.parent)
        source.unlink()
        source.mkdir()
        refuse(kind="directory")
        source.rmdir()
        self.share_file("folder/data")
        self.share_file("new").replace(known)
        refuse()
        self.assert_share_prompt(self.errors.getvalue(), "~/.ssh/known_hosts", known,
                                 "/home/sandbox/.ssh/known_hosts", "file", "read-only", replaced=True)
        self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
        self.assert_no_leases()

    def test_share_replacement_pins_reviewed_file_through_live_proof(self):
        source = self.replace_shared_file()
        reviewed = self.home / "reviewed"

        def change():
            source.rename(reviewed)
            source.touch()
            return "y\n"

        for phase in ("prompt", "save", "mount type"):
            def swap(args):
                if phase in args:
                    change()

            self.container.before = swap
            with self.subTest(phase=phase), self.assertRaisesRegex(SystemExit, "share.*changed"):
                self.launch_with_answers([change if phase == "prompt" else "y\n"])
            reviewed.replace(source)
            with self.assertRaisesRegex(SystemExit, "terminal"):
                self.cli("-w", self.workspace)
            self.assert_no_leases()
        self.assertEqual(len(self.calls("start")), 2)
        self.assertEqual(len(self.calls("stop")), 2)
        self.assertEqual(len(self.container.guest_commands), 1)

    def test_share_replacement_denied_on_failed_checks_still_needs_approval(self):
        self.replace_shared_file()
        config = self.home / ".sbx/config.yaml"
        original = config.read_text()

        def edit():
            config.write_text("share: []")
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "settings changed"):
            self.launch_with_answers([edit])
        config.write_text(original)
        with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
            self.launch_with_answers(["y\n"])
        self.assertEqual(len(self.calls("start")), 2)
        with patch.dict(os.environ, NETWORK_REPLY="ERROR\n"), self.assertRaisesRegex(SystemExit, "network"):
            self.launch_with_answers(["y\n"])
        with patch.dict(self.container.mount_modes, {"/mnt/index": b"41ed"}), self.assertRaisesRegex(SystemExit, "mount"):
            self.launch_with_answers(["y\n"])
        self.assertEqual(len(self.calls("stop")), 4)
        self.assertEqual(len(self.container.guest_commands), 1)
        self.assert_no_leases()
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("-w", self.workspace)

    def test_share_replacement_checks_record_after_input_export_and_live_proof(self):
        self.replace_shared_file()
        project, = (self.home / ".sbx/state").glob("workspaces/sources-*.json")

        def compete():
            state = os.open(self.state, os.O_DIRECTORY)
            try:
                sources = persistent.read_sources(state, project.stem)
                label = persistent.fingerprint({"source": "/mnt/index"})
                sources[label] = change_last_hex_digit(sources[label])
                persistent.write_state(state, "workspaces", project.stem, {
                    "sources": sources, "checksum": persistent.fingerprint({project.stem: sources}),
                })
            finally:
                os.close(state)
            return "yes\n"

        for phase in ("prompt", "save", "mount type"):
            def drift(args):
                if phase in args:
                    compete()

            self.container.before = drift
            with self.subTest(phase=phase), self.assertRaisesRegex(SystemExit, "changed"):
                self.launch_with_answers([compete if phase == "prompt" else "yes\n"])
            self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
            with self.assertRaisesRegex(SystemExit, "terminal"):
                self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 2)
        self.assertEqual(len(self.container.guest_commands), 1)
        self.assert_no_leases()

        def race_start(args):
            if args[0] == "start":
                compete()

        self.container.before = race_start
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["y\n"])
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
        self.assert_boots(3)
        self.assertEqual(len(self.container.guest_commands), 1)

    def test_share_replacement_interrupted_proof_cannot_persist_project_approval(self):
        self.replace_shared_file()
        (self.home / ".sbx/config.yaml").unlink()
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")

        def interrupt(args):
            if "mount type" in args:
                raise KeyboardInterrupt

        self.container.before = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.launch_with_answers(["y\n"])
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        self.assertFalse(json.loads(project.read_bytes()).get("share_approvals"))
        with self.assertRaisesRegex(SystemExit, "unresolved admit"):
            self.launch_with_answers([])
        self.assertEqual(len(self.container.guest_commands), 1)

    def test_share_replacement_trust_drift_before_start_or_during_proof_blocks_approval(self):
        self.replace_shared_file()
        anchor = self.home / "host-cas"
        for phase in ("save", "mount type"):
            def change(args):
                if phase in args:
                    anchor.write_bytes(CA)

            self.container.before = change
            with self.subTest(phase=phase), self.assertRaisesRegex(SystemExit, "stale trust"):
                self.launch_with_answers(["y\n"])
            anchor.unlink()
            with self.assertRaisesRegex(SystemExit, "terminal"):
                self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 2)
        self.assertEqual(len(self.calls("stop")), 2)
        self.assertEqual(len(self.container.guest_commands), 1)
        self.assert_no_leases()

    def test_share_replacement_rechecks_builtin_identity_after_live_proof(self):
        known = self.share_file(".ssh/known_hosts")
        self.replace_shared_file()

        def drift(args):
            if args[-1] == "/mnt/index":
                known.rename(self.home / "saved")
                known.touch()

        self.container.before = drift
        with self.assertRaisesRegex(SystemExit, "shares changed"):
            self.launch_with_answers(["y\n"])
        self.assertEqual(len(self.container.guest_commands), 1)
        self.assertEqual(len(self.calls("stop")), 2)
        self.assert_no_leases()
        (self.home / "saved").replace(known)
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("-w", self.workspace)

    def test_share_replacement_unconfirmed_start_stays_unresolved(self):
        self.replace_shared_file()

        def fail_start(args):
            if args[0] == "start":
                raise SystemExit(9)

        self.container.before = fail_start
        with self.assertRaises(SystemExit) as failure:
            self.launch_with_answers(["y\n"])
        self.assertEqual(failure.exception.code, 9)
        name = self.sandbox(-1)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-start", None)
        with self.assertRaisesRegex(SystemExit, "unresolved start"):
            self.launch_with_answers([])
        self.assert_boots(2, retired=1)
        self.assertEqual(len(self.container.guest_commands), 1)

    def test_changed_target_requires_a_new_project_approval(self):
        self.configure_share_file()
        self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.write_project_config("share: [~/index]")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"])
        self.assertIn("/home/sandbox/index", self.errors.getvalue())
        self.assertFalse(self.root().exists())
        self.assertEqual(len(self.calls("start")), 1)

    def test_mount_review_removing_a_missing_directory_and_changing_ports_with_two_peers(self):
        source = self.home / "data"
        source.mkdir()
        self.share_settings("share: [{source: ~/data, target: /datasets, writable: true}]")
        self.hold_guest("first")
        self.hold_guest("second")
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_bytes()
        source.rmdir()
        self.write_project_config("share: []\nnetwork: {reverse: [9000]}")
        with self.assertRaisesRegex(SystemExit, "share.*terminal"):
            self.cli("-w", self.workspace)
        for answers in (["\n"], ["2\n"], ["1\n", "\n"]):
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(answers)
            preview = self.errors.getvalue()
            self.assertIn("Active Processes: 2", preview)
            self.assertRegex(preview, r"(?m)^-.*directory.*read-write.*data.*?/datasets")
            self.assertIn("+Reverse TCP 9000", preview)
            self.assertIn("Restart Workspace and apply changes", preview)
            self.assertIn("Cancel", preview)
            self.assertNotIn("Continue", preview)
            self.assertEqual(preview.count("[y/N]"), len(answers) - 1)
            self.assertEqual(project.read_bytes(), original)
            self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.launch_with_answers(["1\n", "yes\n"]), 0)
        self.assert_boots(2)
        first, second = (request for _, request in self.calls("workspace-create", "create"))
        self.assertNotEqual(first["run"]["id"], second["run"]["id"])
        self.assertNotEqual(first["sandbox"], second["sandbox"])
        self.assertFalse(self.root().exists())
        self.assertEqual(second["mounts"], [])
        self.assertEqual(self.calls("network")[-1][-1]["reverse"], [9000])
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 3)
        self.assert_no_leases()

    def test_configured_share_join_only_explicit_grants_survive_loss_of_mac_authority(self):
        source = self.configure_share_file()
        alias = self.home / "mac"
        alias.symlink_to(source)
        self.share_file("other")
        self.share_file("extra")
        self.container.mount_modes["/references"] = b"8180"
        self.container.mountinfo += b"53 47 0:30 /share/extra /references ro - virtiofs virtiofs rw\n"
        host = self.share_settings("share: [{source: ~/mac, target: /mnt/index}]")
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}, {source: ~/extra, target: /references}]")

        def approve():
            self.assertIn("/references", self.errors.getvalue())
            self.assertNotIn("/mnt/index", self.errors.getvalue())
            return "y\n"

        def join(*args):
            self.container.on_guest = None
            self.assertEqual(self.cli("-w", self.workspace), 0)
            project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
            original = project.read_bytes()
            before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
            alias.unlink()
            alias.symlink_to("other")
            with self.assertRaisesRegex(SystemExit, "share"):
                self.cli("-w", self.workspace)
            host.unlink()
            self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
            for args in ((), ("-r", 8080)):
                with self.assertRaisesRegex(SystemExit, "cancelled"):
                    self.launch_with_answers(["2\n"], *args)
                preview = self.errors.getvalue()
                self.assertNotIn("Continue", preview)
                self.assertRegex(preview, r"(?i)approval.*?/mnt/index")
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["1\n", "\n"])
            self.assertIn("/references", self.errors.getvalue())
            self.assertIn("/mnt/index", self.errors.getvalue())
            self.assertEqual(project.read_bytes(), original)
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(len(self.calls("workspace-create", "create", "start")), 2)
            self.assertEqual(len(self.container.guest_commands), 2)
            self.share_settings("share: [{source: ~/index, target: /mnt/index}]")
            self.assertEqual(self.cli("-w", self.workspace), 0)
            return 0

        self.container.on_guest = join
        self.assertEqual(self.launch_with_answers([approve], is_first_start=True), 0)
        self.assertEqual(len(self.container.guest_commands), 3)
        self.assert_no_leases()

    def test_configured_share_join_refuses_stale_run_or_replaced_file_without_harming_peer(self):
        source = self.configure_share_file()
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")

        def join(*args):
            self.container.on_guest = None
            project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
            original = project.read_bytes()
            before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
            record = json.loads(original)
            del record["checksum"]
            record["run_id"] = change_last_hex_digit(record["run_id"])
            record["checksum"] = sha256(json.dumps({project.stem: record}, sort_keys=True).encode()).hexdigest()
            project.write_text(json.dumps(record))
            with self.assertRaisesRegex(SystemExit, "share"):
                self.cli("-w", self.workspace)
            project.write_bytes(original)
            source.rename(self.home / "original")
            source.touch()
            with self.assertRaisesRegex(SystemExit, "stale shares") as refused:
                self.cli("-w", self.workspace)
            self.assertRegex(str(refused.exception), "stop.*reopen")
            self.assertNotRegex(str(refused.exception), "recreate|delete|sbx rm")
            self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)
            for args in ((), ("-r", 8080)):
                with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "cancelled"):
                    self.launch_with_answers(["2\n"], *args)
                self.assertNotIn("Continue", self.errors.getvalue())
                self.assertRegex(self.errors.getvalue(), r"(?i)replac.*?/mnt/index")

            def check_replacement(confirmation):
                self.assert_share_prompt(confirmation, "~/index", source, "/mnt/index", "file", "read-only",
                                         replaced=True)
                self.assertIn(".sbx/config.yaml", confirmation)
                self.assertIn("for this Workspace", confirmation)

            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(self.restart_answers("\n", check_replacement))
            self.assertEqual(project.read_bytes(), original)
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(len(self.calls("workspace-create", "create", "start")), 2)
            self.assertEqual(len(self.container.guest_commands), 1)
            (self.home / "original").replace(source)
            self.assertEqual(self.cli("-w", self.workspace), 0)
            return 0

        self.container.on_guest = join
        self.assertEqual(self.launch_with_answers(["yes\n"], is_first_start=True), 0)
        self.assertEqual(len(self.container.guest_commands), 2)
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 1)
        self.assert_no_leases()

    def test_configured_share_restart_requires_combined_destructive_confirmation_and_revalidation(self):
        source = self.configure_share_file()
        alias = self.home / "selected"
        alias.symlink_to(source)
        config = "share: [{source: ~/selected, target: /mnt/index}]"
        project = self.write_project_config(config)

        def restart():
            self.container.after_guest = lambda: None
            project.write_text(config + "\nnetwork: {reverse: [9000]}")
            self.assertEqual(self.launch_with_answers(["2\n"]), 0)
            self.assertNotIn("[y/N]", self.errors.getvalue())

            def check_prompt(prompt):
                self.assertIn("unsaved", prompt)
                self.assertIn("/mnt/index", prompt)
                self.assertIn(str(source), prompt)
                self.assertIn("read-only", prompt)
                self.assertRegex(prompt, "(?i)reverse.*9000")
                self.assertFalse(self.calls("stop", "delete"))

            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(self.restart_answers("\n", check_prompt))

            def replace_link():
                alias.rename(self.home / "original")
                alias.symlink_to(source)
                return "y\n"

            with self.assertRaisesRegex(SystemExit, "share"):
                self.launch_with_answers(["1\n", replace_link])
            (self.home / "original").replace(alias)

            def replace_during_proof(args):
                if args[0] == "status":
                    replace_link()

            self.container.before = replace_during_proof
            with self.assertRaisesRegex(SystemExit, "share"):
                self.launch_with_answers(["1\n", "yes\n"])
            (self.home / "original").replace(alias)
            self.container.before = lambda args: None
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(self.launch_with_answers(self.restart_answers("y\n", check_prompt)), 0)
            self.assertEqual(self.calls("network")[-1][-1]["reverse"], [9000])

        self.container.after_guest = restart
        self.assertEqual(self.launch_with_answers(["y\n"], is_first_start=True), 125)
        self.assert_boots(2)
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        self.assert_no_leases()

    def test_mount_review_replaced_builtin_link_describes_the_source_even_with_an_addition(self):
        source = self.share_file("hosts")
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        link.symlink_to(source)
        self.hold_guest()
        link.rename(self.home / "saved-link")
        link.symlink_to(source)
        self.share_file("notes")
        self.share_settings("share: [~/notes]")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["2\n"])
        preview = self.errors.getvalue()
        self.assertNotIn("Continue", preview)
        self.assertIn("running", preview.lower())
        self.assertIn("after restart", preview.lower())
        self.assertIn(str(source), preview)
        self.assertRegex(preview, "(?i)replac.*known_hosts")
        self.assertIn("/home/sandbox/notes", preview)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.launch_with_answers(["1\n", "y\n"]), 0)
        self.assertIn("for this Workspace", self.errors.getvalue())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(3)

    def test_mount_review_rechecks_new_sources_at_input_and_after_peer_proof(self):
        self.hold_guest()
        source = self.share_file("notes")
        self.write_project_config("share: [~/notes]")

        def replace():
            self.share_file("replacement").replace(source)
            return answer

        def during_proof(args):
            if args[0] == "status":
                replace()

        for answer, replies in (("2\n", [replace]), ("yes\n", ["1\n", replace]), ("yes\n", ["1\n", "yes\n"])):
            self.container.before = during_proof
            with self.subTest(replies=replies), self.assertRaisesRegex(SystemExit, "share.*changed"):
                self.launch_with_answers(replies)
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)

    def test_mount_review_policy_drift_during_stop_preflight_preserves_peer(self):
        self.hold_guest()
        self.share_file("notes")
        config = self.share_settings("share: [~/notes]")

        def revoke(args):
            if args[0] == "workspace-verify" and "workload" in args[1] and "[+] Stopping" in self.errors.getvalue():
                config.write_text("share: []")

        self.container.before = revoke
        with self.assertRaisesRegex(SystemExit, "settings changed"):
            self.launch_with_answers(["1\n", "yes\n"])
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(), "running", 1)

    def test_mount_review_collision_after_stop_fails_without_fallback_or_new_grants(self):
        self.hold_guest()
        self.share_file("notes")
        self.write_project_config("share: [~/notes]\nnetwork: {reverse: [9000]}")
        self.container.guest_error = "ensure"
        with self.assertRaisesRegex(SystemExit, "target"):
            self.launch_with_answers(["1\n", "yes\n"])
        warning = self.errors.getvalue().split("[y/N]")[-1]
        self.assertIn("Processes ended", warning)
        self.assertIn("not confirmed", warning)
        self.assertNotIn("kept", warning)
        self.assertIn("sbx ls", warning)
        self.assert_boots(2)
        self.assertFalse(self.root().exists())
        self.assertFalse(self.root(-1).exists())
        with self.assertRaisesRegex(SystemExit, "approval"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("workspace-create", "create")), 2)
        self.assert_no_leases()

    def test_mount_review_mode_change_requires_fresh_approval_and_live_proof(self):
        source = self.share_file("notes")
        self.share_settings("share: [~/notes]")
        self.hold_guest()
        self.write_project_config("share: [{source: ~/notes, writable: true}]\nnetwork: {reverse: [9000]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["2\n"])
        preview = self.errors.getvalue()
        self.assertNotIn("Continue", preview)
        self.assertRegex(preview, r"(?m)^-.*read-only.*notes")
        self.assertRegex(preview, r"(?m)^\+.*read-write.*notes")

        def check_grant(prompt):
            self.assert_share_prompt(prompt, "~/notes", source, "/home/sandbox/notes", "file", "read-write")
            self.assertIn("9000", prompt)
            self.assertIn("delete", prompt)
            self.assertEqual(prompt.count("[y/N]"), 1)
            self.assertFalse(self.calls("stop", "delete"))

        def wrong_mode(args):
            if args[0] == "start":
                self.container.mount_modes["/home/sandbox/notes"] = b"8180"
                self.container.mountinfo += b"54 47 0:29 /share /home/sandbox/notes ro - virtiofs virtiofs rw\n"

        self.container.before = wrong_mode
        with self.assertRaisesRegex(SystemExit, "mount"):
            self.launch_with_answers(self.restart_answers("yes\n", check_grant))
        self.assertIn("Processes ended", self.errors.getvalue())
        self.assert_boots(2)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        with self.assertRaisesRegex(SystemExit, "approval"):
            self.cli("-w", self.workspace)

    def test_mount_review_requires_live_proof_even_when_only_the_workspace_was_mounted(self):
        self.hold_guest()
        self.share_file("notes")
        self.share_settings("share: [~/notes]")

        def add_unexpected_mount(args):
            if args[0] == "status":
                self.container.mountinfo += b"54 47 0:29 /share /unexpected ro - virtiofs virtiofs rw\n"

        self.container.before = add_unexpected_mount
        with self.assertRaisesRegex(SystemExit, "unexpected host mount"):
            self.launch_with_answers(["1\n", "yes\n"])
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("start")), 1)

    def test_configured_share_restart_requires_live_mount_proof_before_ending_peer(self):
        self.configure_share_file()
        self.write_project_config("share: [{source: ~/index, target: /mnt/index}]")

        def restart():
            self.container.after_guest = lambda: None

            def change_live_mode(args):
                if args[0] == "status":
                    self.container.mountinfo = self.container.mountinfo.replace(b"/mnt/index ro", b"/mnt/index rw")

            self.container.before = change_live_mode
            with self.assertRaisesRegex(SystemExit, "mount"):
                self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
            self.assertFalse(self.calls("stop", "delete"))

        self.container.after_guest = restart
        self.assertEqual(self.launch_with_answers(["y\n"], is_first_start=True), 0)
        self.assertEqual(len(self.calls("start")), 1)
        self.assert_no_leases()

    def grant_writable_file(self):
        source = self.share_file("output/index")
        self.defaults = {"share": [{"source": str(source), "target": "/mnt/index", "writable": True}]}
        self.enterContext(patch("sbx.workspace.launch.load_defaults", return_value=self.defaults))
        self.container.set_image_layers(archive([("mnt", tarfile.DIRTYPE, "")], mode="w:gz"), archive([]))
        self.container.mount_modes["/mnt/index"] = b"8180"
        self.container.mountinfo = MOUNTINFO + b"52 47 0:29 /share/index /mnt/index rw,relatime - virtiofs virtiofs rw\n"

    def assert_unsafe_share_image(self):
        with self.assertRaisesRegex(SystemExit, "share") as refused:
            self.cli("-w", self.workspace)
        self.assertNotIn("private-marker", str(refused.exception))
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec", "delete"))
        self.assertFalse(list((self.home / ".sbx/state").glob("workspaces/project-*.json")))
        self.assert_no_leases()

    def test_share_image_refuses_link_in_lower_layer_before_mount_preparation(self):
        self.grant_writable_file()
        self.container.set_image_layers(archive([("./mnt", tarfile.SYMTYPE, "/private-marker")], mode="w:gz"), archive([]))
        self.assert_unsafe_share_image()

    def test_share_image_cannot_hide_an_implicit_directory(self):
        self.grant_writable_file()
        self.container.set_image_layers(archive([]), archive([("mnt/index/private-marker", tarfile.REGTYPE, b"x")]))
        self.assert_unsafe_share_image()

    def test_share_image_cannot_hide_an_empty_regular_file_at_the_target(self):
        self.grant_writable_file()
        self.container.set_image_layers(archive([("mnt", tarfile.DIRTYPE, "")]),
                                        archive([("mnt/index", tarfile.REGTYPE, b"")]))
        self.assert_unsafe_share_image()

    def test_share_image_checks_the_pinned_manifest(self):
        self.grant_writable_file()
        saved = self.container.saved_image
        self.container.set_image_layers(archive([]), archive([]))
        self.container.saved_image = saved
        self.assert_unsafe_share_image()

    def test_share_image_rejects_a_substituted_layer_under_its_original_digest(self):
        self.grant_writable_file()
        self.container.set_image_layers(archive([]), archive([("notes", tarfile.REGTYPE, b"first")]))
        saved = self.container.saved_image
        # A same-size payload change preserves both tar headers and the manifest.
        self.container.saved_image = saved.replace(b"first", b"other")
        self.assert_unsafe_share_image()
        self.container.saved_image = saved
        self.assertEqual(self.cli("-w", self.workspace), 0)

    def test_share_image_refuses_invalid_layer_even_after_valid_headers(self):
        self.grant_writable_file()
        invalid = archive([("mnt", tarfile.DIRTYPE, "")])[:512] + b"x" * 1024
        self.container.set_image_layers(archive([]), invalid)
        self.assert_unsafe_share_image()

    def test_target_failure_rejects_prepare_and_discards_the_environment(self):
        self.grant_writable_file()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        for _ in range(2):
            with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
                self.cli("-w", self.workspace)
            self.assertEqual(len(self.calls("prepare")), 1)
            self.assert_no_leases()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(4)
        first, *resumes = [fields for _, fields in self.calls("ensure")]
        for request in resumes:
            self.assertNotEqual(request["slot"], first["slot"])
            self.assertEqual(request["previous"], {})
            self.assertTrue(request["create"])

    def test_fresh_mount_targets_include_companions_without_initial_history(self):
        self.grant_writable_file()
        self.share_file(".ssh/known_hosts")
        self.container.manifest = None
        for image in ("ubuntu", "codex", "ubuntu", "codex"):
            self.assertEqual(self.cli(image, "-w", self.workspace), 0)
        one, two, three, four = [r for _, r in self.calls("ensure")]
        self.assertNotEqual(one["slot"], two["slot"])
        for first, resumed in ((one, three), (two, four)):
            self.assertEqual(first["previous"], {})
            self.assertNotEqual(first["slot"], resumed["slot"])
            self.assertEqual(resumed["previous"], {})
            for request in (first, resumed):
                self.assertEqual({mount["destination"]: mount["kind"] for mount in request["mounts"]},
                                 {"/mnt/index": "file", "/home/sandbox/.ssh/known_hosts": "file"})

    def test_fresh_directory_target_error_blocks_access_before_prepare(self):
        self.grant_writable_file()
        self.defaults["share"][0]["source"] = str(self.home / "output")
        self.container.mount_modes["/mnt/index"] = b"41ed"
        self.assertEqual(self.cli("-w", self.workspace), 0)
        with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("release")), 1)
        self.assertEqual(self.calls("ensure")[-1][1]["previous"], {})
        self.assertEqual(self.calls("ensure")[-1][1]["mounts"][0]["kind"], "directory")
        self.assertEqual(self.cli("-w", self.workspace), 0)

    def test_share_rechecks_image_paths_after_slow_fresh_preflight(self):
        self.grant_writable_file()

        def change_path(args):
            if args[:2] == ["image", "save"]:
                tag = self.home / ("tag-" + args[-1].replace("/", "-"))
                row = json.loads(tag.read_text())
                row["variants"][0]["config"]["config"]["Env"] = ["HOME=/home/sandbox", "PATH=/mnt:/bin"]
                tag.write_text(json.dumps(row))

        self.container.before = change_path
        self.assert_unsafe_share_image()

    def test_share_runtime_refusal_on_an_owned_stopped_disk_keeps_management_available(self):
        self.grant_writable_file()

        original = []

        def change_environment(args):
            if args[0] == "inspect":
                original.append(self.disk().read_text())
                row = json.loads(original[-1])
                row["configuration"]["initProcess"]["environment"] = ["HOME=/home/sandbox", "PATH=/mnt:/bin"]
                self.disk().write_text(json.dumps(row))

        self.container.before = change_environment
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("start", "exec"))
        self.assert_no_leases()
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(), "unresolved-create", None)
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.cli("stop", "--force", self.sandbox())
        self.container.before = lambda args: None
        self.disk().write_text(original[0])
        self.confirm("stop", "--force", self.sandbox())
        self.assertFalse(self.root(-1).exists())

    def test_share_rechecks_same_file_link_hops_between_create_and_start(self):
        self.grant_writable_file()
        link = self.home / "selected"
        link.symlink_to("output/index")
        self.defaults["share"] = [{"source": "~/selected", "target": "/mnt/index"}]
        self.container.mountinfo = self.container.mountinfo.replace(b"/mnt/index rw", b"/mnt/index ro")

        def replace_link(args):
            if args[0] == "workspace-create":
                link.rename(self.home / "previous")
                link.symlink_to("output/index")

        self.container.before = replace_link
        with self.assertRaisesRegex(SystemExit, "share"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("start", "exec"))
        self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())

    def test_share_rechecks_source_after_slow_image_and_disk_checks(self):
        self.grant_writable_file()
        source = self.home / "output/index"
        original = self.home / "moved"

        def replace(args):
            if args[:2] == ["image", "save"]:
                source.rename(original)
                source.write_text("replacement")

        self.container.before = replace
        with self.assertRaisesRegex(SystemExit, "share"):
            self.cli("-w", self.workspace)
        original.replace(source)
        self.assertFalse(self.calls("workspace-create", "create", "start"))
        self.container.before = lambda args: None
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.container.before = replace
        with self.assertRaisesRegex(SystemExit, "share"):
            self.cli("-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 1)
        original.replace(source)
        self.container.before = lambda args: None
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_no_leases()

    def bare_workspace(self, workspace):
        with patch.object(self.container, "mountinfo", MOUNTINFO):
            return self.cli("--no-config", "-w", workspace)

    def launch_with_peer(self, first, second, *, allow=False):
        def on_guest(*args):
            self.container.on_guest = None
            before = self.calls("workspace-create", "create", "start", "stop", "delete")
            if allow:
                self.assertEqual(second(), 0)
            else:
                with self.assertRaisesRegex(SystemExit, "overlap"):
                    second()
                self.assertEqual(self.calls("workspace-create", "create", "start", "stop", "delete"), before)
            return 0

        self.container.on_guest = on_guest
        self.assertEqual(first(), 0)
        self.assertIsNone(self.container.on_guest)
        self.assert_no_leases()

    def test_share_active_workspace_and_extra_exclude_each_other_in_both_orders(self):
        self.grant_writable_file()
        def shared():
            return self.cli("-w", self.workspace)

        def workspace():
            return self.bare_workspace(self.home / "output")

        self.launch_with_peer(workspace, shared)
        self.launch_with_peer(shared, workspace)

    def test_share_active_builtin_and_writable_parent_exclude_each_other_in_both_orders(self):
        self.grant_writable_file()
        self.share_file(".ssh/known_hosts")
        self.container.mount_modes["/mnt/index"] = b"41ed"
        other = self.home / "other"
        other.mkdir()

        def builtin():
            with patch.dict(self.defaults, {"share": [], "ssh": {"known_hosts": True}}), patch.object(
                self.container, "mountinfo", MOUNTINFO,
            ):
                return self.cli("-w", other)

        def shared():
            with patch.dict(self.defaults, {"ssh": {"known_hosts": False}, "share": [
                {"source": "~/.ssh", "target": "/mnt/index", "writable": True},
            ]}):
                return self.cli("-w", self.workspace)

        self.launch_with_peer(builtin, shared)
        self.launch_with_peer(shared, builtin)

    def test_share_active_link_route_is_protected_in_both_orders(self):
        self.grant_writable_file()
        links = self.home / "links"
        links.mkdir()
        (links / "index").symlink_to(self.home / "output/index")
        self.defaults["share"] = [{"source": "~/links/index", "target": "/mnt/index"}]
        self.container.mountinfo = self.container.mountinfo.replace(b"/mnt/index rw", b"/mnt/index ro")

        def shared():
            return self.cli("-w", self.workspace)

        def workspace():
            return self.bare_workspace(links)

        self.launch_with_peer(shared, workspace)
        self.launch_with_peer(workspace, shared)

    def test_share_active_workspace_cannot_be_hidden_by_replacing_its_path(self):
        self.grant_writable_file()
        other = self.home / "output"
        moved = self.home / "moved"

        def after_rename():
            other.rename(moved)
            other.mkdir()
            self.defaults["share"][0]["source"] = "~/moved/index"
            return self.cli("-w", self.workspace)

        self.launch_with_peer(lambda: self.bare_workspace(other), after_rename)

    def test_share_active_concurrent_starts_serialize_even_on_fresh_workspaces(self):
        self.grant_writable_file()
        self.container.manifest = None
        other = self.home / "output"
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.bare_workspace(other), 0)
        child = self.process("--no-config", "-w", other, WAIT="start exec")
        starting = self.wait_for(child, "start")
        flock = fcntl.flock

        def on_lock(fd, operation):
            try:
                return flock(fd, operation | fcntl.LOCK_NB)
            except BlockingIOError:
                if operation & fcntl.LOCK_NB:
                    raise
                # Let the first VM finish starting when the second actually contends.
                starting.unlink()
                return flock(fd, operation)

        with patch("fcntl.flock", on_lock), self.assertRaisesRegex(SystemExit, "overlap"):
            self.cli("-w", self.workspace)
        self.wait_for(child, "exec").unlink()
        self.finish(child, 0)
        self.assertEqual(len(self.calls("start")), 3)
        self.assert_no_leases()

    def test_share_active_independently_approved_same_directory_is_allowed(self):
        self.grant_writable_file()
        self.defaults["share"][0]["source"] = "~/output"
        self.container.mount_modes["/mnt/index"] = b"41ed"
        other = self.home / "other"
        other.mkdir()

        def read_only():
            self.defaults["share"][0]["writable"] = False
            self.container.mountinfo = self.container.mountinfo.replace(b"/mnt/index rw", b"/mnt/index ro")
            return self.cli("-w", other)

        self.launch_with_peer(lambda: self.cli("-w", self.workspace), read_only, allow=True)

    def test_share_runtime_uses_checked_workload_environment_before_release(self):
        self.grant_writable_file()
        self.container.on_guest = lambda *args: 0
        runtime = self.container.runtime

        def checked(command, options):
            result = runtime(command, options)
            if command[1] == "workspace-verify" and self.calls("prepare"):
                response = json.loads(result.stdout)
                for row in response.get("images", {}).values():
                    row["variants"][0]["config"]["config"]["Env"].append("LD_LIBRARY_PATH=/mnt")
                result.stdout = json.dumps(response).encode()
            return result

        self.container.runtime = checked
        with self.assertRaisesRegex(SystemExit, "overlap"):
            self.cli("-w", self.workspace)
        self.assertTrue(self.calls("prepare"))
        self.assertFalse(self.calls("release"))
        self.assert_no_leases()

    def test_share_runtime_shadow_denied_before_reservation_and_create(self):
        self.grant_writable_file()
        self.build_studio(["/mnt/index"])
        for tag in self.home.glob("tag-sbx-studio:*"):
            row = json.loads(tag.read_text())
            row["variants"][0]["config"]["config"]["Env"] = ["PATH=/mnt/tools:/bin", "HOME=/home/sandbox"]
            tag.write_text(json.dumps(row))
        for target in ("/mnt/index", "/mnt/tools/library"):
            self.defaults["share"][0]["target"] = target
            with self.subTest(target=target), self.assertRaisesRegex(SystemExit, "overlap"):
                self.cli("studio", "-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec", "delete"))
        state = self.home / ".sbx/state"
        self.assertFalse(list(state.glob("workspaces/sbx-p-*.json")) + list(state.glob("workspaces/project-*.json")))
        self.assert_no_leases()

    def test_share_runtime_environment_paths_checked_on_create_join_and_restart(self):
        self.grant_writable_file()
        self.container.on_guest = lambda *args: 0

        def check_denied():
            before = self.calls("workspace-create", "create", "start", "exec", "stop")
            for path in ("/mnt/index", "//mnt/index", "../mnt/index"):
                self.defaults["env"] = {"PYTHONPATH": f"/private-marker:{path}"}
                with self.subTest(path=path):
                    with self.assertRaisesRegex(SystemExit, "overlap") as denied:
                        self.cli("-w", self.workspace)
                    self.assertNotIn("private-marker", str(denied.exception))
            self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop"), before)
            self.defaults.pop("env")

        self.assertEqual(self.cli("build", "ubuntu", "--no-config"), 0)
        check_denied()

        def on_guest(*args):
            self.container.on_guest = lambda *args: 0
            check_denied()
            return 0

        self.container.on_guest = on_guest
        self.assertEqual(self.cli("-w", self.workspace), 0)
        check_denied()
        self.assert_no_leases()

    def test_share_live_mode_mismatch_prevents_guest_access_and_releases_new_starts(self):
        self.grant_writable_file()
        valid = self.container.mountinfo
        self.container.mountinfo = valid.replace(b"/mnt/index rw", b"/mnt/index ro")
        with self.assertRaisesRegex(SystemExit, "mount"):
            self.cli("-w", self.workspace)
        self.assertFalse([call for call in self.calls("exec") if call[1] == "-it"])
        name = self.calls("start")[-1][1]
        self.assertEqual(self.calls("stop", "delete")[-1], ["delete", name])
        self.assert_no_leases()
        self.container.mountinfo = valid
        with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
            self.cli("-w", self.workspace)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)

    def test_share_live_type_mismatch_refuses_join_without_stopping_peer(self):
        self.grant_writable_file()

        failures = []

        def on_guest(command, environment):
            self.container.on_guest = None
            self.container.mount_modes["/mnt/index"] = b"41ed"
            try:
                self.cli("-w", self.workspace)
            except SystemExit as error:
                failures.append(str(error))
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
            self.assert_inventory_row(self.sandbox(), "running", 1)
            return 0

        self.container.on_guest = on_guest
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertIn("mount", "".join(failures))
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        self.assert_no_leases()

    def test_share_follows_current_command_and_loaded_settings(self):
        command = ["/opt/tools/claude", "--user", "example"]
        self.build_studio(command)
        for path in (".ssh/known_hosts", ".claude/CLAUDE.md", ".claude/skills/write/SKILL.md",
                     ".claude/skills/skip/SKILL.md", ".claude/settings.json", ".codex/AGENTS.md"):
            self.share_file(path)
        settings = "ssh: {known_hosts: false}\nclaude: {instructions: false, settings: true, skills: [write]}"
        config = self.share_settings(settings)

        def replace_settings(args):
            if args[0] == "system":
                config.write_text("{}")

        self.container.before = replace_settings
        with self.assertRaisesRegex(SystemExit, "settings changed"):
            self.cli("studio", "-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec"))
        self.container.before = lambda args: None
        config.write_text(settings)
        self.assertEqual(self.cli("studio", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[0], files=[".claude/settings.json"],
                                directories=[".claude/skills/write"])
        self.build_studio(["codex"])
        self.assertEqual(self.cli("studio", "-w", self.workspace), 0)
        self.assert_boots(2)
        self.assertEqual([guest for _, guest in self.container.guest_commands], [command, ["codex"]])
        self.assertEqual(self.cli("--no-config", "studio", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1])
        self.assert_process_values_private("private-marker")

    def test_share_linked_skill_records_only_the_resolved_directory_and_rejects_retargeting(self):
        target = self.share_file("dotfiles/first/SKILL.md").parent
        other = self.share_file("dotfiles/second/SKILL.md").parent
        link = self.home / ".agents/skills/review"
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        create, = self.calls("workspace-create", "create")
        self.assertEqual(create[1]["mounts"], [{
            "source": str(target), "destination": "/home/sandbox/.agents/skills/review",
            "kind": "directory", "writable": False,
        }])
        link.unlink()
        link.symlink_to(other)
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("codex", "-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 1)
        self.assert_retired(1)

    def test_replacing_a_link_or_its_resolved_file_requires_reapproval(self):
        target = self.share_file("dotfiles/hosts")
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        link.symlink_to(target)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        create, = self.calls("workspace-create", "create")
        self.assertEqual(create[1]["mounts"], [{"source": str(target), "destination": "/home/sandbox/.ssh/known_hosts",
                                               "kind": "file", "writable": False}])
        link.unlink()
        link.symlink_to("../dotfiles/hosts")
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        self.assertEqual(self.launch_with_answers(["y\n"]), 0)
        self.assert_boots(2)
        before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
        moved = target.rename(target.with_name("other"))
        link.unlink()
        link.symlink_to(moved)
        with self.subTest("same inode, different path"), self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        target.write_bytes(moved.read_bytes())
        link.unlink()
        link.symlink_to(target)
        with self.subTest("same path, different inode"), self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)

    def test_builtin_changes_apply_after_stop_without_losing_management(self):
        known = self.share_file(".ssh/known_hosts")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[0], files=[".ssh/known_hosts"])
        known.write_text("in-place edit")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        config = self.share_settings("ssh: {known_hosts: false}")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1])
        config.unlink()
        skill = self.share_file(".claude/skills/new/SKILL.md")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1], files=[".ssh/known_hosts"],
                                directories=[".claude/skills/new"])
        skill.unlink()
        known.rename(self.home / "original")
        known.write_text("in-place edit")
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("claude", "-w", self.workspace)
        known.unlink()
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1])
        self.assert_boots(5)
        self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())

    def test_synchronous_create_rejection_without_a_vm_keeps_the_disk_unresolved(self):
        known = self.share_file(".ssh/known_hosts")
        attempted_runs = []

        def reject_create(command, **options):
            if command[1] != "workspace-create":
                return self.container(command, **options)
            self.assertEqual(Path(command[0]).name, "sbx-runtime")
            request = json.loads(options["input"])
            attempted_runs.append(request["run"])
            mount, = request["mounts"]
            self.assertEqual(mount["source"], str(known))
            known.unlink()
            return subprocess.CompletedProcess(command, 1, b"")

        self.run_container.side_effect = reject_create
        with self.assertRaisesRegex(SystemExit, "cannot confirm sbx-runtime workspace-create"):
            self.cli("-w", self.workspace)
        name = self.sandbox()
        disk = self.root().stat()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-create", None)
        self.share_file(".ssh/known_hosts")
        for args in (("stop", "--force", name), ("-w", self.workspace)):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "unresolved create"):
                self.cli(*args)
        run, = attempted_runs
        self.assertIn(run, [request["run"] for _, request in self.calls("workspace-verify")])
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        self.assertFalse(self.calls("start", "exec", "stop", "delete"))
        self.assertTrue(os.path.samestat(disk, self.root().stat()))
        self.assert_no_leases()

    def test_share_rechecks_replaced_known_hosts_before_start_and_command(self):
        known = self.share_file(".ssh/known_hosts")
        for phase in ("workspace-create", "start"):
            def replace(args):
                if args[0] == phase:
                    known.rename(self.home / phase)
                    known.write_text("replacement")

            with self.subTest(phase=phase):
                workspace = self.home / f"project-{phase}"
                workspace.mkdir()
                self.container.before = replace
                with self.assertRaisesRegex(SystemExit, "share"):
                    self.cli("-w", workspace)
                run = self.calls("workspace-create")[-1][1]["run"]["id"]
                self.assertEqual(self.calls("delete")[-1], ["delete", run])
                self.assertEqual(len(self.calls("start")), int(phase == "start"))
                self.assertFalse(self.calls("exec", "release"))

    def test_share_loss_after_create_or_during_start_reclaims_only_the_idle_workspace(self):
        for phase, message in (("workspace-create", "share"), ("start", "known_hosts")):
            with self.subTest(phase=phase):
                known = self.share_file(".ssh/known_hosts")
                if phase == "start":
                    self.share_settings("ssh: {known_hosts: true}")

                def dispatch(command, **options):
                    if phase == command[1] == "start":
                        known.unlink()
                    result = self.container(command, **options)
                    if phase == command[1] == "workspace-create":
                        self.assertEqual(result.returncode, 0)
                        known.unlink()
                    return result

                self.run_container.side_effect = dispatch
                self.run_container.reset_mock()
                with self.assertRaisesRegex(SystemExit, message):
                    self.cli("-w", self.workspace)
                run = self.calls("workspace-create", "create")[-1][1]["run"]["id"]
                expected = [["start", run], ["stop", run]] if phase == "start" else []
                expected.append(["delete", run])
                actions = [call.args[0][1:] for call in self.run_container.call_args_list]
                self.assertEqual([call for call in actions if call[0] in ("start", "exec", "stop", "delete")], expected)
                self.assert_no_leases()
                self.assertFalse(self.root(-1).exists())
                self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))

    def test_share_refused_join_keeps_the_active_peer_and_its_lease(self):
        known = self.share_file(".ssh/known_hosts")
        first = self.process("-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        name = self.sandbox()
        try:
            config = self.share_settings("ssh: {known_hosts: false}")
            with self.assertRaisesRegex(SystemExit, name):
                self.cli("-w", self.workspace)
            config.unlink()
            record, = (self.home / ".sbx/state").glob("workspaces/project-*.json")

            def revoke_during_join(args):
                if (args[0] == "workspace-verify" and "workload" in args[1]
                        and len(json.loads(record.read_text())["processes"]) == 2):
                    known.chmod(0o666)

            self.container.before = revoke_during_join
            with self.assertRaisesRegex(SystemExit, "share"):
                self.cli("-w", self.workspace)
            self.assertEqual([call[-2] for call in self.calls("exec") if call[1] != "-it"],
                             [".sbx mount", "mount type"] * 2)
            self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
            self.assertFalse(self.calls("stop", "delete"))
            self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
            self.assert_inventory_row(name, "running", 1)
        finally:
            marker.unlink()
            self.finish(first, 0)
        self.assert_no_leases()

    def test_mount_review_history_stays_absent_until_restart_is_confirmed(self):
        peer = self.process("claude", "-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        history = self.home / ".claude/projects"
        self.write_project_config("claude: {sessions: true}")
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("claude", "-w", self.workspace)
        self.assertFalse(history.exists())
        self.assertEqual(self.launch_with_answers(["2\n"], "claude"), 0)
        self.assertFalse(history.exists())
        self.assertIn("-Reverse TCP 8080", self.errors.getvalue())
        self.assertIn("host.sbx:8080", self.errors.getvalue())
        self.write_project_config("claude: {sessions: true}\nnetwork: {reverse: [9000]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["1\n", "\n"], "claude")
        preview = self.errors.getvalue()
        self.assertRegex(preview, r"(?im)^\+.*history.*read-write.*projects/-workspace")
        self.assertIn("9000", preview)
        self.assertFalse(history.exists())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.launch_with_answers(["1\n", "y\n"], "claude"), 0)
        mount, = self.calls("workspace-create", "create")[-1][1]["mounts"]
        self.assertEqual(mount["destination"], "/home/sandbox/.claude/projects/-workspace")
        self.assertTrue(mount["writable"])
        self.assertTrue(Path(mount["source"]).is_dir())
        self.assertEqual(self.calls("network")[-1][-1]["reverse"], [9000])
        self.assert_boots(2)

    def test_mount_review_history_lost_during_preview_is_not_recreated(self):
        peer = self.process("claude", "-w", self.workspace, WAIT="guest")
        self.wait_for(peer, "guest")
        history = self.home / ".claude/projects" / re.sub("[^a-zA-Z0-9]", "-", str(self.workspace))
        history.mkdir(parents=True)
        self.write_project_config("claude: {sessions: true}")
        moved = self.home / "saved-history"
        known = self.share_file(".ssh/known_hosts")
        stat = os.stat

        def move_after_check(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if path == known and not moved.exists():
                history.rename(moved)
            return info

        with patch("os.stat", move_after_check), self.assertRaises(SystemExit):
            self.launch_with_answers(["\n"], "claude")
        self.assertTrue(moved.is_dir())
        self.assertFalse(history.exists())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)

    def test_mount_review_missing_previous_history_requires_replacement_consent_before_creation(self):
        self.share_settings("claude: {sessions: true}")
        peer = self.process("claude", "-w", self.workspace, WAIT="guest")
        self.wait_for(peer, "guest")
        history = Path(self.calls("workspace-create", "create")[0][1]["mounts"][0]["source"])
        history.rename(self.home / "old-history")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["1\n", "\n"], "claude")
        preview, _, confirmation = self.errors.getvalue().partition("Choice [3]:")
        self.assertNotIn("Continue", preview)
        self.assertRegex(confirmation, "(?i)replac.*history")
        self.assertIn(str(history), confirmation)
        self.assertFalse(history.exists())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.launch_with_answers(["1\n", "yes\n"], "claude"), 0)
        self.assertTrue(history.is_dir())
        self.assert_boots(2)

    def test_share_sessions_only_binds_one_writable_project_and_checks_inspected_options(self):
        self.share_settings("claude: {sessions: true}")
        source = self.share_file(".claude/CLAUDE.md")
        self.share_file(".claude/projects/-other/history.jsonl")
        first = self.process("claude", "-w", self.workspace, WAIT="guest")
        release = self.wait_for(first, "guest")
        row = json.loads(self.disk().read_text())
        mounts = row["configuration"]["mounts"]
        instructions, workspace, history, data = mounts
        self.assertEqual(data["destination"], "/run/sbx-data")
        self.assertEqual((instructions["source"], instructions["options"]), (str(source), ["ro"]))
        self.assertEqual((workspace["source"], workspace["options"]), (str(self.workspace), []))
        bucket = self.home / ".claude/projects" / "".join(c if c.isalnum() else "-" for c in str(self.workspace))
        self.assertTrue(bucket.is_dir())
        self.assertEqual((history["source"], history["destination"], history["options"]),
                         (str(bucket), "/home/sandbox/.claude/projects/-workspace", []))
        (bucket / "memory").write_text("new content")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        for mount in (instructions, history):
            with self.subTest(mount=mount["destination"]):
                mount["options"] = [] if mount is instructions else ["ro"]
                self.disk().write_text(json.dumps(row))
                with self.assertRaisesRegex(SystemExit, "verify"):
                    self.cli("claude", "-w", self.workspace)
                mount["options"] = ["ro"] if mount is instructions else []
        self.assertEqual(len(self.calls("start")), 1)
        self.disk().write_text(json.dumps(row))
        release.unlink()
        self.finish(first, 0)
        self.assertFalse(self.root().exists())
        self.assertEqual((bucket / "memory").read_text(), "new content")

    def listen_agent(self):
        path = str(self.home / "agent")
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(path)
        listener.listen(64)
        os.environ["SSH_AUTH_SOCK"] = path
        return path

    def observe_start_sockets(self):
        sockets = []

        def dispatch(command, **options):
            if command[1] != "start":
                return self.container(command, **options)
            # An ambient change at dispatch must not redirect an admitted start.
            with patch.dict(os.environ, SSH_AUTH_SOCK="late-change"):
                sockets.append((options.get("env") or os.environ).get("SSH_AUTH_SOCK"))
                return self.container(command, **options)

        self.run_container.side_effect = dispatch
        return sockets

    def agent_events(self, name):
        events = []
        for call in self.calls("start", "exec", "bootstrap"):
            if call[0] == "bootstrap":
                if call[1]["run"] == name and call[1]["ssh"]:
                    events.append("prepare")
                continue
            if name not in call:
                continue
            options = call[1:call.index(name)]
            if call[0] == "start":
                events.append("start")
            elif "-it" in options:
                events.append("guest")
        return events

    def test_share_agent_disabled_without_config(self):
        path = self.listen_agent()
        self.share_settings("ssh: {forward_agent: true}")
        sockets = self.observe_start_sockets()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertTrue(self.calls("workspace-create")[0][1]["ssh"])
        self.assertEqual(sockets, [path])
        self.assertEqual(self.agent_events(self.calls("start")[0][1]), ["start", "prepare", "guest"])
        self.assert_process_values_private(path)
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[1])
        self.assertEqual(self.agent_events(self.calls("start")[1][1]), ["start", "guest"])
        self.assertEqual(sum(call[-1] == "/proc/self/mountinfo" for call in self.calls("exec")), 2)

    def test_share_agent_prepared_on_each_persistent_start_but_not_join(self):
        path = self.listen_agent()
        self.share_settings("ssh: {forward_agent: true}")
        sockets = self.observe_start_sockets()
        for _ in range(2):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        for _, request in self.calls("workspace-create", "create"):
            self.assertTrue(request["ssh"])
        self.assertEqual(sockets, [path, path])
        first = self.process("-w", self.workspace, WAIT="exec", SSH_AUTH_SOCK=path)
        marker = self.wait_for(first, "exec")
        try:
            self.assertEqual(self.cli("-w", self.workspace), 0)
            one, two, joined = [run for _, run in self.calls("start")]
            for run in (one, two):
                self.assertEqual(self.agent_events(run), ["start", "prepare", "guest"])
            self.assertEqual(self.agent_events(joined), ["start", "prepare", "guest", "guest"])
            self.assert_process_values_private(path)
        finally:
            marker.unlink()
            self.finish(first, 0)

    def test_mount_review_new_agent_is_not_forwarded_on_continue(self):
        self.hold_guest()
        self.listen_agent()
        self.share_settings("ssh: {forward_agent: true}")
        self.assertEqual(self.launch_with_answers(["2\n"]), 0)
        preview = self.errors.getvalue()
        self.assertRegex(preview, r"(?im)^\+.*SSH agent.*signatures")
        self.assertNotIn("[y/N]", preview)
        self.assertEqual(self.agent_events(self.calls("start")[0][1]), ["start", "guest", "guest"])
        self.assertFalse(self.calls("stop", "delete"))

    def test_share_agent_replacement_denies_join_and_requires_review_after_stop(self):
        path = self.listen_agent()
        config = self.share_settings("ssh: {forward_agent: true}")
        first = self.process("-w", self.workspace, WAIT="exec", SSH_AUTH_SOCK=path)
        marker = self.wait_for(first, "exec")
        name = self.sandbox()
        try:
            old = Path(path).rename(self.home / "old-agent")
            with patch.dict(os.environ, SSH_AUTH_SOCK=str(old)), self.assertRaisesRegex(SystemExit, name):
                self.cli("-w", self.workspace)
            self.listen_agent()
            with self.assertRaisesRegex(SystemExit, name):
                self.cli("-w", self.workspace)
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["1\n", "\n"])
            preview, _, confirmation = self.errors.getvalue().partition("Choice [3]:")
            self.assertNotIn("Continue", preview)
            self.assertRegex(preview, "(?i)replac.*SSH agent")
            self.assertIn("signatures", confirmation)
            self.assertIn(path, confirmation)
            config.write_text("ssh: {forward_agent: false}")
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.launch_with_answers(["2\n"])
            self.assertRegex(self.errors.getvalue(), r"(?m)^-.*SSH agent")
            self.assertNotIn("Continue", self.errors.getvalue())
            config.write_text("ssh: {forward_agent: true}")
            self.assertFalse(self.calls("stop", "delete"))
        finally:
            marker.unlink()
            self.finish(first, 0)
        with self.assertRaisesRegex(SystemExit, "replacement"):
            self.cli("-w", self.workspace)
        config.unlink()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertFalse(self.calls("workspace-create", "create")[-1][1]["ssh"])
        self.assertEqual(len(self.calls("start")), 2)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 2)
        Path(path).unlink()
        self.assertFalse(self.root().exists())

    def test_share_agent_lost_at_inventory_blocks_create(self):
        path = self.listen_agent()
        self.share_settings("ssh: {forward_agent: true}")

        def remove(args):
            if args[0] == "list":
                Path(path).unlink()

        self.container.before = remove
        with self.assertRaisesRegex(SystemExit, "SSH_AUTH_SOCK"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec"))
        self.assert_no_leases()

    def test_share_agent_replaced_during_startup_blocks_guest_access(self):
        path = Path(self.listen_agent())
        self.share_settings("ssh: {forward_agent: true}")
        for phase in ("workspace-create", "start"):
            with self.subTest(phase=phase):
                project = self.home / phase
                project.mkdir()

                def replace(args):
                    if args[0] == phase:
                        path.rename(project.with_suffix(".old"))
                        self.listen_agent()

                self.container.before = replace
                self.run_container.reset_mock()
                with self.assertRaisesRegex(SystemExit, "share"):
                    self.cli("-w", project)
                actions = [call.args[0][1] for call in self.run_container.call_args_list]
                self.assertEqual(actions.count("start"), int(phase == "start"))
                self.assertNotIn("exec", actions)
                self.assert_no_leases()

    def test_share_agent_preparation_failure_releases_only_owned_resources(self):
        self.listen_agent()
        self.share_settings("ssh: {forward_agent: true}")

        with patch.object(self.container, "guest_error", "ensure"), self.assertRaisesRegex(SystemExit, "target"):
            self.cli("-w", self.workspace)
        self.assertTrue(self.calls("workspace-create")[0][1]["ssh"])
        self.assertTrue(self.calls("bootstrap")[0][1]["ssh"])
        self.assertTrue(self.calls("ensure")[0][1]["ssh"])
        self.assertFalse(self.calls("prepare"))
        start, = self.calls("start")
        self.assertFalse(self.calls("release"))
        self.assertFalse([args for args in self.calls("exec") if args[1] == "-it"])
        self.assertEqual(self.calls("stop", "delete"), [["stop", start[1]], ["delete", start[1]]])
        self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())

    def test_share_inspect_rechecks_actual_mounts_at_admission(self):
        self.share_file(".ssh/known_hosts")
        for phase in ("stopped", "running"):
            with self.subTest(phase=phase):
                project = self.home / phase
                project.mkdir()
                disk = None

                def change_mode(args):
                    nonlocal disk
                    if args[0] == "workspace-create":
                        run = args[1]["run"]["id"]
                        disk = self.home / ("vm-" + run)
                    if disk and (args[:2] == ["image", "inspect"] or args == ["host-cas"]
                                 or args[0] == "workspace-images"
                                 or (args[0] == "workspace-verify" and "workload" in args[1])):
                        row = json.loads(disk.read_text())
                        if row["status"]["state"] == phase:
                            row["configuration"]["mounts"][0]["options"] = []
                            disk.write_text(json.dumps(row))

                self.container.before = change_mode
                self.run_container.reset_mock()
                with self.assertRaisesRegex(SystemExit, "verify"):
                    self.cli("-w", project)
                actions = [call.args[0][1] for call in self.run_container.call_args_list]
                self.assertEqual(actions.count("start"), int(phase == "running"))
                self.assertNotIn("exec", actions)
                self.assertNotIn("delete", actions)
                self.container.before = lambda args: None
                row = json.loads(disk.read_text())
                row["configuration"]["mounts"][0]["options"] = ["ro"]
                disk.write_text(json.dumps(row))
                self.confirm("stop", "--force", self.sandbox(-1))
                self.assert_no_leases()

    def test_missing_process_import_never_falls_back_to_the_image(self):
        self.build_studio(["/usr/bin/printenv"])
        config = self.home / ".sbx/config.yaml"
        config.write_text("env: [LITERAL=private-marker, MODE]")
        config.chmod(0o600)
        self.run_container.reset_mock()
        for value in (None, "private-marker\udcff"):
            if value is None:
                os.environ.pop("MODE", None)
            else:
                os.environ["MODE"] = value
            with self.subTest(value=value):
                with self.assertRaises(SystemExit) as error:
                    self.cli("studio", "-w", self.workspace)
                self.assertEqual(error.exception.code, 2)
                self.assertIn("MODE", self.errors.getvalue())
                self.assertNotIn("private-marker", self.errors.getvalue() + self.output.getvalue())
                self.run_container.assert_not_called()

    def build_process_probe(self, script):
        self.build_studio(["/bin/bash", "probe"])
        (self.workspace / "probe").write_text(script + "\nexit 37\n")
        (self.home / "guest").mkdir()
        self.enterContext(patch("sbx.runtime.git.SYSTEM_CONFIG", os.devnull))

    def studio_process(self, *flags, suffix=()):
        outputs = []

        def on_guest(command, environment):
            # Run the image command locally with a synthetic guest home and only the CLI-forwarded grants.
            environment["HOME"] = str(self.home / "guest")
            with spawn(command, env=environment, cwd=self.workspace, text=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    output, errors = child.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
                self.assertEqual(errors, "")
                outputs.append(output)
                return child.returncode

        self.container.on_guest = on_guest
        self.assertEqual(self.cli(*flags, "studio", "-w", self.workspace, *suffix), 37, self.errors.getvalue())
        output, = outputs
        return output

    def test_guest_arguments_follow_the_full_image_command_through_env_and_git(self):
        self.build_process_probe(r'''printf '%s\0' "$0" "$MODE" "$@"
/usr/bin/git config --get user.name''')
        self.container.git_user = {"name": "Guest Author"}
        config = self.home / ".sbx/config.yaml"
        config.write_text("env: [MODE=process]")
        config.chmod(0o600)
        arguments = ["-p", "review this", "", "한 글", "$(false); $HOME * ' \"", "--", "--help", "--no-config"]
        output = self.studio_process(suffix=("--", *arguments))
        self.assertEqual(output.split("\0"), ["probe", "process", *arguments, "Guest Author\n"])

    def assert_process_values_private(self, *values):
        files = [self.home / "calls", *self.home.glob("vm-*"), *self.home.glob(".sbx/state/**/*.json")]
        observations = self.output.getvalue() + self.errors.getvalue() + "".join(path.read_text() for path in files)
        for value in values:
            self.assertNotIn(value, observations)

    def test_persistent_process_environment(self):
        self.build_process_probe("/usr/bin/printenv")
        os.environ.update(MODE="host-marker", HOST_EMPTY="", EMPTY="discard", UNLISTED="host-only")
        config = self.home / ".sbx/config.yaml"
        config.write_text("env: [MODE, HOST_EMPTY, EMPTY=, '_key2= literal-marker=$HOME $(false) = ']")
        config.chmod(0o600)

        def remove_import_after_capture(args):
            if args[0] == "system":
                os.environ.pop("MODE", None)

        self.container.before = remove_import_after_capture
        entries = self.studio_process().splitlines()
        self.assertNotIn("MODE", os.environ)
        self.assertEqual([item for item in entries if item.startswith("MODE=")], ["MODE=host-marker"])
        for item in ("KEEP=original", "HOST_EMPTY=", "EMPTY=", "_key2= literal-marker=$HOME $(false) = "):
            self.assertIn(item, entries)
        self.assertFalse(any(item.startswith(("UNLISTED=", "SBX_EXEC_")) for item in entries))
        self.assert_process_values_private("literal-marker", "host-marker", "host-only")

    def test_active_process_defaults(self):
        self.build_process_probe('printf "%s:%s" "$MODE" "$KEEP"\n'
                                 '[[ -z $GIT_CONFIG_SYSTEM ]] || /usr/bin/git config --get user.name')
        first = self.process("studio", "-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        config = self.home / ".sbx/config.yaml"
        try:
            config.write_text("env: [MODE, KEEP=literal-marker]\ngit: {}")
            config.chmod(0o600)
            for value, author in (("first-marker", "First Author"), ("second-marker", "Second Author")):
                os.environ["MODE"] = value
                self.container.git_user = {"name": author}
                self.assertEqual(self.studio_process(), f"{value}:literal-marker{author}\n")
            config.unlink()
            self.container.git_user = {}
            self.assertEqual(self.studio_process(), "image:original")
            self.assertEqual(self.cli("ls"), 0)
            self.assert_process_values_private("first-marker", "second-marker", "literal-marker",
                                               "First Author", "Second Author")
            actions = self.calls("workspace-create", "create", "start", "network")
            self.assertEqual([call[0] for call in actions], ["workspace-create", "start", "network"])
            self.assertEqual(self.calls("stop"), [])
        finally:
            marker.unlink()
            self.finish(first, 0)

    def test_persistent_process_git_defaults(self):
        self.build_process_probe('[[ -z $GIT_CONFIG_SYSTEM ]] || /usr/bin/git var GIT_AUTHOR_IDENT')
        self.container.git_user = {"name": "Host Marker", "email": "host@example.invalid"}
        self.assertTrue(self.studio_process().startswith("Host Marker <host@example.invalid> "))
        self.assert_process_values_private("Host Marker", "host@example.invalid")
        self.run_container.reset_mock()
        config = self.home / ".sbx/config.yaml"
        explicit = "git: {user: {name: Config Marker, email: config@example.invalid}}\n"
        config.write_text(explicit)
        config.chmod(0o600)
        self.assertTrue(self.studio_process().startswith("Config Marker <config@example.invalid> "))
        self.assert_process_values_private("Config Marker", "config@example.invalid")
        config.write_text(explicit + "env: [GIT_AUTHOR_NAME=Environment Marker]")
        self.assertTrue(self.studio_process().startswith("Environment Marker <config@example.invalid> "))
        self.assert_process_values_private("Environment Marker", "config@example.invalid")
        system = self.home / "system"
        system.write_text("[user]\nname = System Marker\nemail = system@example.invalid\n")
        config.write_text(explicit + f"env: ['GIT_CONFIG_SYSTEM={system}']")
        self.assertTrue(self.studio_process().startswith("System Marker <system@example.invalid> "))
        self.assertNotIn("git", [call.args[0][0] for call in self.run_container.call_args_list])
        self.assert_process_values_private("Config Marker", "config@example.invalid", "Environment Marker", str(system))
        self.assertFalse((self.home / "guest/.gitconfig").exists())

    def test_no_config_skips_process_defaults(self):
        self.build_process_probe("/usr/bin/printenv")
        self.container.git_user = {"name": "Host Marker", "email": "host@example.invalid"}
        os.environ.pop("MISSING_IMPORT", None)
        config = self.home / ".sbx/config.yaml"
        config.write_text("env: [MISSING_IMPORT, MODE=private-marker]\n"
                          "git: {user: {name: Explicit, email: explicit@example.invalid}}")
        config.chmod(0o600)
        entries = self.studio_process("--no-config").splitlines()
        self.assertIn("MODE=image", entries)
        self.assertFalse(any(item.startswith("GIT_CONFIG_SYSTEM=") for item in entries))
        self.assert_process_values_private("private-marker", "host@example.invalid", "explicit@example.invalid")
        self.assertNotIn("git", [call.args[0][0] for call in self.run_container.call_args_list])

    def test_built_user_command_and_nondefault_absolute_path_survive_recipe_removal(self):
        recipe = self.build_studio(["/bin/bash", "--noprofile"])
        recipe.unlink()
        with chdir(self.workspace):
            self.assertEqual(self.cli("studio"), 0)
        self.assertEqual(self.cli("studio", "-w", self.workspace), 0)
        self.assertEqual([cmd for _, cmd in self.container.guest_commands], [["/bin/bash", "--noprofile"]] * 2)
        self.assertEqual(len(self.calls("build", "workspace-provision")), 4)
        first, second = [request["source"] for _, request in self.calls("workspace-provision")]
        self.assertEqual(first, second)
        self.assertRegex(first["bundle"], r"^global/studio/[0-9a-f]{64}$")
        self.assertEqual([r.get("prepared") for _, r in self.calls("ensure")], [True, True])

    def test_user_image_missing_during_setup_must_not_trigger_implicit_build(self):
        path = self.state / "images/image-studio.json"
        for directory in (self.state.parent, self.state, path.parent):
            directory.mkdir(mode=0o700)
        path.write_text("{}")
        path.chmod(0o600)

        def remove_record(args):
            if args[0] == "system":
                path.unlink()

        self.container.before = remove_record
        with self.assertRaisesRegex(SystemExit, "`sbx build studio`"):
            self.cli("studio", "-w", self.workspace)
        self.assertEqual(self.calls("build", "workspace-create", "create", "start"), [])

    def test_different_images_have_separate_slots_and_run_their_own_commands(self):
        for image in ("codex", "claude", "pi", "ubuntu", "codex"):
            self.assertEqual(self.cli(image, "-w", self.workspace), 0)
        self.assertEqual([cmd[0] for _, cmd in self.container.guest_commands],
                         ["codex", "claude", "pi", "/bin/bash", "codex"])
        self.assert_boots(5)
        slots = [request["slot"] for _, request in self.calls("ensure")]
        self.assertNotEqual(slots[0], slots[-1])
        self.assertEqual(len(set(slots)), 5)
        self.assertEqual(len(self.calls("workspace-provision")), 5)

    def test_image_locked_through_creation_not_during_interaction(self):
        observed = []

        def contend(args):
            if args[0] == "workspace-create" or args[:2] == ["exec", "-it"]:
                with (self.home / ".sbx/state/locks/images.lock").open() as competitor:
                    if args[0] == "workspace-create":
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    else:
                        fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    observed.append(args[0])

        self.container.before = contend
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(observed, ["workspace-create", "exec"])

    def test_guest_exit_one_stops_after_confirmed_status_and_reclaims_disk(self):
        self.container.status = 1
        self.assertEqual(self.cli("-w", self.workspace), 1)
        start, probe, client, *statuses, cleanup, stop, delete = self.calls(
            "start", "exec", "status", "clean", "stop", "delete",
        )
        instance = start[1]
        self.assertEqual(probe[:2], ["exec", instance])
        self.assertEqual(probe[-1], "/proc/self/mountinfo")
        self.assertTrue(statuses)
        self.assertTrue(all(witness == ["status", cleanup[1]] for witness in statuses))
        self.assertEqual(client[1:], ["-it", "--user", "0:0", "--workdir", "/", instance,
                                     "/opt/sbx/sbx-guest", "attach", cleanup[1]["process"]])
        self.assertEqual(self.container.guest_commands, [(instance, ["/bin/bash"])])
        self.assertFalse((self.home / client[-1]).exists())
        self.assertEqual(stop, ["stop", instance])
        self.assertEqual(delete, ["delete", instance])
        self.assertFalse(self.root().exists())
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 1)
        self.assert_boots(2)
        self.assertEqual(len(self.calls("build", "workspace-provision")), 3)

    def test_workspace_option_mounts_directories_named_like_commands_or_options(self):
        self.container.status = 37
        with chdir(self.home), patch.dict(os.environ, CONTAINER_DEFAULT_PLATFORM="linux/amd64"):
            Path("--no-config").symlink_to(self.workspace)
            for directory in ("ls", "ps", "shell", "images", "build", "stop", "rm", "-project", "--no-config"):
                Path(directory).mkdir(exist_ok=True)
                for args in [("-w", f"./{directory}"), (f"--workspace={directory}",)]:
                    with self.subTest(args=args):
                        self.assertEqual(self.cli(*args), 37)
                        request = self.calls("workspace-create", "create")[-1][1]
                        self.assertEqual(request["workspace"], str(Path(directory).resolve()))

    def test_aliases_and_rebuild_use_current_image_command_and_fresh_processes(self):
        alias = self.home / "alias"
        alias.symlink_to(self.workspace)
        variant = self.home / self.workspace.name.swapcase()
        self.assertEqual(self.cli("ubuntu", "-w", alias), 0)
        self.assertEqual(self.cli("build", "ubuntu"), 0)
        self.assertFalse(self.root().exists())
        for path, code in ((self.workspace, 143), (variant if variant.exists() else alias, 255)):
            self.container.status = code
            self.assertEqual(self.cli("ubuntu", "-w", path), code)
        self.assertEqual(len(self.calls("build")), 2)
        self.assertEqual(len(self.calls("workspace-provision")), 3)
        self.assert_boots(3)
        clients = [args for args in self.calls("exec") if args[1] == "-it"]
        self.assertEqual(len({args[-1] for args in clients}), 3)
        self.assertEqual([cmd for _, cmd in self.container.guest_commands], [["/bin/bash"]] * 3)

    def test_rebuild_changes_command_for_fresh_environments(self):
        original = ["/bin/bash", "--noprofile"]
        refreshed = ["/bin/sh", "-i"]
        self.build_studio(original)
        self.assertEqual(self.cli("studio", "-w", self.workspace), 0)
        original_id = self.calls("start")[0][1]

        self.build_studio(refreshed)
        fresh = self.home / "fresh"
        fresh.mkdir()
        self.assertEqual(self.cli("studio", "-w", fresh), 0)
        self.assertEqual(self.cli("studio", "-w", self.workspace), 0)

        first, (fresh_id, command), resumed = self.container.guest_commands
        self.assertEqual(first, (original_id, original))
        self.assertNotEqual(fresh_id, original_id)
        self.assertEqual(command, refreshed)
        self.assertEqual(resumed, (self.calls("start")[-1][1], refreshed))
        self.assertEqual(self.sandbox_boots(), [self.sandbox(), self.sandbox(1), self.sandbox(2)])

    def disk(self):
        path, = self.home.glob("vm-*")
        return path

    def test_rejects_wrong_runtime_ownership_or_context(self):
        self.hold_guest()
        original = self.disk().read_text()
        labels = json.loads(original)["configuration"]["labels"]
        for key, value in (
            ("id", "another"), ("configuration.id", "another"), ("configuration.labels", {}),
            ("configuration.labels", {**labels, "sbx.instance": change_last_hex_digit(labels["sbx.instance"])}),
            ("configuration.labels", {**labels, "sbx.project": change_last_hex_digit(labels["sbx.project"])}),
            ("configuration.image.reference", "sbx/ubuntu:latest"),
            ("configuration.image.descriptor.digest", "sha256:" + "e" * 64),
            ("configuration.mounts", []), ("configuration.useInit", False), ("configuration.ssh", True),
            ("configuration.publishedPorts", ["8080"]), ("configuration.publishedSockets", ["ssh"]),
            ("configuration.networks", [{"network": "default"}]), ("status.networks", [{}]),
            ("configuration.capAdd", []), ("configuration.capAdd", ["CAP_NET_ADMIN", "CAP_SYS_ADMIN"]),
            ("configuration.capDrop", ["CAP_NET_ADMIN"]), ("configuration.dns.nameservers", ["8.8.8.8"]),
            ("configuration.dns.searchDomains", ["private"]), ("configuration.dns.options", ["rotate"]),
            ("configuration.platform.os", "other"), ("configuration.initProcess.user", {}),
            ("configuration.initProcess.environment", ["PATH=/usr/bin", "HOME=/root"]),
            ("configuration.initProcess.environment", ["PATH=/workspace:/usr/bin", "HOME=/home/sandbox"]),
            ("configuration.initProcess.environment", {"PATH=/opt/bin": 0, "HOME=/home/sandbox": 1}),
            ("configuration.initProcess.workingDirectory", "/root"),
            ("configuration.initProcess.executable", "/bin/bash"), ("configuration.initProcess.arguments", []),
        ):
            row = json.loads(original)
            *parts, field = key.split(".")
            parent = row
            for part in parts:
                parent = parent[part]
            parent[field] = value
            self.disk().write_text(json.dumps(row))
            with self.subTest(key=key, value=value), self.assertRaises(SystemExit):
                self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("start", "delete")), 1)
        row = json.loads(original)
        row["configuration"]["platform"]["variant"] = "v8"
        self.disk().write_text(json.dumps(row))
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)

    def test_unexpected_nic_at_creation_or_start_blocks_setup_and_guest(self):
        for phase in ("stopped", "running"):
            workspace = self.home / phase
            workspace.mkdir()

            def add_nic(args):
                if args[0] == "inspect":
                    disk = self.home / ("vm-" + args[1])
                    row = json.loads(disk.read_text())
                    if row["status"]["state"] == phase:
                        row["status"]["networks"] = [{"network": "default"}]
                        disk.write_text(json.dumps(row))

            self.container.before = add_nic
            with self.subTest(phase=phase):
                with self.assertRaises(SystemExit):
                    self.cli("-w", workspace)
                self.assertFalse(self.calls("exec", "network"))
                self.assertTrue(self.root(-1).exists())
                self.assertEqual(len(self.calls("start")), int(phase == "running"))

    def test_workspace_settings_must_be_mounted_read_only_before_guest_access(self):
        parent, settings = MOUNTINFO.splitlines(keepends=True)
        writable = settings.replace(b"ro,relatime", b"rw,relatime")
        writable_on_read_only_superblock = writable.replace(b"virtiofs rw", b"virtiofs ro")
        for mode in ((), ("--no-config",)):
            for data in (parent, settings.replace(b"/.sbx ", b"/.sbx-old "), parent + writable,
                         writable_on_read_only_superblock, MOUNTINFO + writable_on_read_only_superblock, None):
                with self.subTest(mode=mode, mountinfo=data):
                    self.container.mountinfo = data
                    with self.assertRaisesRegex(SystemExit, r"\.sbx"):
                        self.cli(*mode, "-w", self.workspace)
                    self.assertFalse([call for call in self.calls("exec") if call[1] == "-it"])
                    name = self.calls("start")[-1][1]
                    self.assertEqual(self.calls("stop", "delete")[-1], ["delete", name])
                    self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())

    def test_workspace_settings_link_swap_during_mount_check_blocks_guest_access(self):
        for mode in ((), ("--no-config",)):
            workspace = self.home / f"probe-{len(mode)}"
            workspace.mkdir()

            def replace(args):
                if args[-1] == "/proc/self/mountinfo":
                    settings = workspace / ".sbx"
                    settings.rename(workspace / "old")
                    settings.symlink_to("old")

            self.container.before = replace
            with self.subTest(mode=mode), self.assertRaisesRegex(SystemExit, r"\.sbx"):
                self.cli(*mode, "-w", workspace)
        self.assertFalse([call for call in self.calls("exec") if call[1] == "-it"])
        self.assert_no_leases()

    def test_workspace_settings_missing_mount_refuses_join_without_stopping_peer(self):
        first, marker = self.hold_guest()
        self.container.mountinfo = b""
        with self.assertRaisesRegex(SystemExit, r"\.sbx"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(), "running", 1)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        marker.unlink()
        self.finish(first, 0)
        self.assert_no_leases()

    def test_missing_workspace_protection_blocks_join_but_allows_recovery_on_a_fresh_run(self):
        first, _ = self.hold_guest()
        original = self.disk().read_text()
        row = json.loads(original)
        name = self.sandbox()
        row["configuration"].pop("readonlyPaths")
        self.disk().write_text(json.dumps(row))

        def refused():
            before = self.calls("workspace-create", "create", "start", "stop", "exec", "delete")
            with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
                self.cli("-w", self.workspace)
            self.assertEqual(self.calls("workspace-create", "create", "start", "stop", "exec", "delete"), before)

        with self.subTest(status="running"):
            refused()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 1)
        self.assert_inventory_row(name, "unknown", None)
        first.kill()
        self.finish(first, -9)
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.cli("stop", "--force", name)
        self.assertFalse(self.calls("stop", "delete"))
        self.disk().write_text(original)
        self.confirm("stop", "--force", name)
        self.assertFalse(self.root(-1).exists())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)
        self.assertFalse(self.root(-1).exists())

    def test_incompatible_network_blocks_join_but_allows_verified_stop_and_removal(self):
        self.hold_guest()
        original = self.disk().read_text()
        row = json.loads(original)
        name = self.sandbox()
        row["configuration"].update(networks=[{"network": "default"}], capAdd=[])
        del row["configuration"]["dns"]
        self.disk().write_text(json.dumps(row))
        before = self.calls("workspace-create", "create", "start", "stop", "exec", "delete")
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.cli("-w", self.workspace)
        self.assertEqual(self.calls("workspace-create", "create", "start", "stop", "exec", "delete"), before)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 1)
        self.assert_inventory_row(name, "unknown", None)
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.cli("stop", "--force", name)
        self.assertFalse(self.calls("stop", "delete"))
        self.disk().write_text(original)
        self.assertEqual(self.force_stop(name, "y\n"), 0)
        self.assertFalse(self.root(-1).exists())

    def test_immutable_stage_is_checked_after_create_and_on_resume(self):
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        stage, = (p for p in self.home.glob("tag-*") if not p.name.endswith(":latest"))
        original = stage.read_bytes()
        stage.unlink()
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])
        stage.write_bytes(original)
        second = self.home / "second"
        second.mkdir()

        def change_stage(args):
            if args[0] == "workspace-create":
                row = json.loads(original)
                row["variants"][0]["digest"] = "sha256:" + "9" * 64
                stage.write_text(json.dumps(row))

        self.container.before = change_stage
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", second)
        self.assertEqual(len(self.calls("start")), 1)
        self.assertFalse(self.root(-1).exists())
        self.assertEqual(len(self.calls("build")), 1)

    def test_rejects_workspace_replacement_before_create_or_resume(self):
        def replace():
            self.workspace.rename(self.home / "original")
            self.workspace.mkdir()

        def during_build(args):
            if args[0] == "build":
                replace()

        self.container.before = during_build
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(self.calls("workspace-create", "create", "start"), [])
        self.container.before = lambda args: None
        self.create_idle_vm()
        self.workspace.rename(self.home / "retired")
        self.workspace.mkdir()
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("start")), 1)

    def test_inventory_keeps_id_visible_without_claiming_changed_runtime(self):
        self.hold_guest()
        row = json.loads(self.disk().read_text())
        row["configuration"]["mounts"][0]["options"] = ["ro"]
        self.disk().write_text(json.dumps(row))
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 1)
        self.assert_inventory_row(self.sandbox(), "unknown", None)
        problem = "cannot verify the workspace VM configuration"
        self.assertEqual(self.errors.getvalue(), f"sbx: {problem}\n")
        table = self.terminal_inventory(status=1)
        self.assert_color(table, "unknown", "yellow")
        self.assertIn("?", table.plain.split())
        diagnostic = Text.from_ansi(self.errors.getvalue())
        self.assertEqual(diagnostic.plain.splitlines(), [f"ERROR: {problem}"])
        self.assert_color(diagnostic, "ERROR:", "red")
        self.assertTrue(diagnostic.get_style_at_offset(Console(), 0).bold)
        for action in (("stop",), ("stop", "--force")):
            for target in (self.sandbox(), self.sandbox()[6:18]):
                with self.assertRaisesRegex(SystemExit, "verify"):
                    self.cli(*action, target)
        self.assertEqual(self.calls("delete"), [])

    def test_terminal_inventory_escapes_runtime_diagnostics(self):
        self.leave_detached_workspace()
        message = "inspection failed\n\x1b[2Jhidden"

        def fail_inspection(args):
            if args[0] == "list":
                raise OSError(message)

        self.container.before = fail_inspection
        self.assertEqual(self.cli("ls"), 1)
        self.assertEqual(self.errors.getvalue(), message + "\n")
        self.terminal_inventory(status=1, NO_COLOR="1")
        self.assertEqual(self.errors.getvalue(), "ERROR: inspection failed\\n\\x1b[2Jhidden\n")
        message = "ERROR: inspection failed"
        self.terminal_inventory(status=1, NO_COLOR="1")
        self.assertEqual(self.errors.getvalue(), message + "\n")

    def test_missing_disk_is_red_and_has_no_allocation(self):
        self.create_idle_vm()
        name = self.sandbox()
        self.root().unlink()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 1)
        row = json.loads(self.output.getvalue())
        self.assertEqual((row["id"], row["state"], row["environment_count"], row["processes"]),
                         (name, "missing", None, None))
        self.assert_inventory_row(name, "missing", None)
        self.assertNotIn("stop -f", self.errors.getvalue())
        self.assertIn("disk", self.errors.getvalue())
        table = self.terminal_inventory(status=1)
        self.assert_color(table, "missing", "red")
        self.assertIn("?", table.plain.split())
        diagnostic = Text.from_ansi(self.errors.getvalue())
        self.assertIn("disk", diagnostic.plain)
        self.assert_color(diagnostic, "ERROR:", "red")

    def test_inconsistent_id_index_rejects_both_entry_and_management(self):
        self.create_idle_vm()
        name = self.sandbox()
        index = self.home / ".sbx/state/workspaces" / (name + ".json")
        row = json.loads(index.read_text())
        row["token"] = "different"
        index.write_text(json.dumps(row))
        short = name.removeprefix("sbx-p-")[:12]
        for args in (("ubuntu", "-w", self.workspace), ("stop", name), ("stop", short), ("stop", "-f", short),
                     ("stop", name, "--force")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.cli(*args)
        self.assert_boots(1, retired=0)

    def test_missing_or_corrupt_record_never_creates_a_second_disk(self):
        self.create_idle_vm()
        state = self.home / ".sbx/state"
        record, = state.glob("workspaces/project-*.json")
        original = json.loads(record.read_text())
        for value in ({}, {**original, "intent": {}}, {**original, "sessions": None}, None):
            if value is None:
                record.unlink()
            else:
                record.write_text(json.dumps(value))
            with self.subTest(value=value is None), self.assertRaises(SystemExit):
                self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("workspace-create", "create", "start")), 2)

    def process(self, *args, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, **env):
        code = "import sys; sys.path.insert(0, sys.argv.pop(1)); import workspace_runtime; workspace_runtime.run_cli()"
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", code, Path(__file__).parent, *args],
            stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, text=True,
            env={"HOME": str(self.home), **env},
        )
        self.addCleanup(child.communicate, timeout=4)
        self.addCleanup(child.kill)
        return child

    def test_terminal_restore_error_keeps_cleanup_and_fails_the_launch(self):
        with patch.dict(os.environ, NO_COLOR="1"), patch("os.set_blocking", side_effect=OSError("lost\nterminal")):
            self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 1)
        self.assertEqual(self.errors.getvalue().splitlines().count("ERROR: cannot restore terminal: lost\\nterminal"), 1)
        self.assertEqual(len(self.calls("delete")), 1)

    def test_persistent_terminal_restore_failure_after_success_is_reported(self):
        with patch("os.set_blocking", side_effect=OSError("lost terminal")):
            self.assertEqual(self.cli("-w", self.workspace), 1)
        self.assertIn("cannot restore terminal", self.errors.getvalue())
        self.assert_retired(1)

    def test_transport_signal_cannot_replace_the_authoritative_guest_exit(self):
        self.container.transport = -9
        self.container.status = 37
        self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 37)
        self.assertNotIn("uncertain", self.errors.getvalue())
        self.assert_retired(1)

    def test_lost_transport_reports_corrupt_state_without_claiming_guest_exit(self):
        def corrupt_record():
            project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
            project.write_text("{}")

        self.container.after_guest = corrupt_record
        self.container.transport = -9
        with self.assertRaisesRegex(SystemExit, "corrupt"):
            self.cli("-w", self.workspace)
        self.assertNotIn("--force", self.errors.getvalue())
        self.assertFalse(self.calls("stop", "delete"))

    def test_lost_transport_restores_pty_and_retains_unverified_guest(self):
        master, terminal = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, terminal)
        settings = termios.tcgetattr(terminal)
        child = self.process("ubuntu", "-w", self.workspace, stdin=terminal, TRANSPORT="-9", NO_STATUS="1")
        self.assertTrue(select.select([child.stderr], [], [], 5)[0])
        warning = child.stderr.readline()
        self.assertIsNone(child.poll())
        child.terminate()
        _, errors = child.communicate(timeout=5)
        self.assertEqual(child.returncode, 143, errors)
        self.assertTrue(os.get_blocking(terminal))
        self.assertEqual(termios.tcgetattr(terminal), settings)
        self.assertIn("uncertain", warning)
        self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(), "recovery", None)
        table = self.terminal_inventory()
        fields = table.plain.splitlines()[1].split()
        self.assertEqual(fields[1], "recovery")
        self.assertEqual(fields[3:5], ["?", "?"])
        self.assertEqual(fields[6:8], ["?", "?"])
        self.assert_color(table, "recovery", "yellow")
        with self.assertRaisesRegex(SystemExit, "sbx stop --force"):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(self.calls("stop", "delete"), [])

    def wait_for(self, child, name):
        deadline = time.monotonic() + 4
        marker = self.home / name
        while not marker.exists():
            if child.poll() is not None:
                self.fail(child.communicate())
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for {name}")
            time.sleep(0.01)
        return marker

    def finish(self, child, status):
        output = child.communicate(timeout=4)
        self.assertEqual(child.returncode, status, output)

    def test_project_forward_lasts_through_receipt_until_vm_stop(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        observed = []

        def terminal(args):
            if args[:2] == ["exec", "-it"]:
                self.wait_for_publication(port, True)
                observed.append("terminal")
            if args[0] == "status":
                self.wait_for_publication(port, True)
                observed.append("receipt")

        self.container.before = terminal
        self.assertEqual(self.cli("-w", self.workspace, "--forward", port), 0)
        self.assertEqual(observed, ["terminal", "receipt"])
        self.assertEqual(self.container.port_worker.wait(timeout=1), 0)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))

    def test_project_forward_shutdown_is_not_reported_as_monitor_failure(self):
        (self.home / "listening").write_text("")
        release = persistent.release_gateway

        def slow_release(state, name):
            release(state, name)
            time.sleep(0.7)  # Keep the launcher alive through the next status poll.

        with patch.object(persistent, "release_gateway", slow_release):
            self.assertEqual(self.cli("-f", self.available_port(), "-w", self.workspace), 0)
        self.assertEqual(self.errors.getvalue(), "")

    def test_shared_forward_warns_about_late_conflicts_and_retries_without_displacing_service(self):
        with socket.create_server(("127.0.0.1", 0)) as canary:
            address = canary.getsockname()
            listening = self.home / "listening"
            listening.write_text("")

            def terminal(args):
                if args[:2] != ["exec", "-it"]:
                    return
                listening.write_text(str(address[1]))
                deadline = time.monotonic() + 3
                while f"127.0.0.1:{address[1]}" not in self.errors.getvalue():
                    if time.monotonic() > deadline:
                        self.fail("missing conflict diagnostic for an occupied Mac port")
                    time.sleep(0.02)
                self.assertIn("another port", self.errors.getvalue())
                canary.close()
                self.wait_for_publication(address[1], True)
                with socket.create_connection(address, timeout=2) as client:
                    self.assertEqual(client.recv(1), b"\xff")

            self.container.before = terminal
            self.assertEqual(self.cli("-w", self.workspace, "-f", address[1]), 0)

    def test_shared_forward_monitor_failure_warns_the_active_terminal_without_exec_noise(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))

        def terminal(args):
            if args[:2] == ["exec", "-it"]:
                (self.home / "invalid").write_bytes(b"4\nprivate-marker")
                self.wait_for_exit(int((self.home / "watchers").read_text()))
                deadline = time.monotonic() + 2
                while "monitor" not in self.errors.getvalue():
                    if time.monotonic() > deadline:
                        self.fail("no warning after the forward monitor failed")
                    time.sleep(0.02)

        self.container.before = terminal
        self.container.status = 37
        with tempfile.TemporaryFile() as errors, redirect_descriptor(2, errors.fileno()):
            self.assertEqual(self.cli("-w", self.workspace, "-f", port), 37)
            errors.seek(0)
            self.assertNotIn(b"private-marker", errors.read())
        self.assertNotIn("private-marker", self.errors.getvalue())

    def test_shared_forward_monitor_loss_blocks_join_without_mutating_the_peer(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        first = self.process("-w", self.workspace, "-f", str(port), WAIT="exec")
        marker = self.wait_for(first, "exec")
        try:
            self.wait_for_publication(port, True)
            (self.home / "invalid").write_bytes(b"?\n")
            self.wait_for_publication(port, False)
            self.wait_for_exit(int((self.home / "watchers").read_text()))
            with self.assertRaisesRegex(SystemExit, "monitor"):
                self.cli("-w", self.workspace, is_terminal=True)
            self.assertNotIn("Monitoring", self.errors.getvalue())
            self.assert_single_guest()
            self.assertEqual(self.calls("stop"), [])
        finally:
            marker.unlink()
            self.finish(first, 0)

    def test_shared_forward_inherits_each_direction_and_rejects_masked_source_changes(self):
        default, explicit = self.available_port(), self.available_port()
        (self.home / "listening").write_text(f"{default} {explicit}")
        config = self.write_network_policy(f"{{forward: [{default}], reverse: [8080]}}")
        first = self.process("-w", self.workspace, "-f", str(explicit), WAIT="exec")
        marker = self.wait_for(first, "exec")
        try:
            self.wait_for_publication(explicit, True)
            self.wait_for_publication(default, False)
            with patch.dict(os.environ, NO_COLOR="1"):
                self.assertEqual(self.cli("-w", self.workspace, "--reverse", 8080, is_terminal=True), 0)
                receipt = self.errors.getvalue()
                self.assertIn(f"127.0.0.1:{explicit}", receipt)
                self.assertIn("host.sbx:8080", receipt)
                self.assertNotIn(f"127.0.0.1:{default}", receipt)
            with self.assertRaisesRegex(SystemExit, "network"):
                self.cli("-w", self.workspace, "-f", default)
            config.write_text("network: {reverse: [8080]}")
            with self.assertRaisesRegex(SystemExit, "network"):
                self.cli("-w", self.workspace, "-f", explicit)
            self.assertEqual(len(self.calls("network")), 1)
            self.assertEqual(len((self.home / "watchers").read_text().splitlines()), 1)
        finally:
            marker.unlink()
            self.finish(first, 0)
        self.write_network_policy(f"{{forward: [{default}]}}")

        def check_default(args):
            if args[:2] == ["exec", "-it"]:
                self.wait_for_publication(default, True)
                self.wait_for_publication(explicit, False)

        self.container.before = check_default
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("workspace-provision")), 2)

    def test_shared_forward_relay_survives_requesting_terminal_until_last_exit(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        first = self.process("-w", self.workspace, "-f", str(port), WAIT="exec", NAME="first", STATUS="7",
                             TOKEN="private-token", PYTHONPATH=str(self.workspace))
        original = self.wait_for(first, "first")
        self.wait_for_publication(port, True)
        second = self.process("ubuntu", "-w", self.workspace, WAIT="exec", NAME="second", STATUS="37")
        joining = self.wait_for(second, "second")
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        self.assertEqual(len(self.calls("start")), 1)
        original.unlink()
        self.finish(first, 7)
        self.assertEqual(self.calls("stop"), [])
        with socket.create_connection(("127.0.0.1", port), timeout=3) as client, client.makefile("rb") as response:
            body = bytes(range(256)) * 128
            client.sendall(body)
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(response.read(), b"\xff" + str(port).encode() + body + b"\x00END")
        self.assertEqual(len((self.home / "watchers").read_text().splitlines()), 1)
        joining.unlink()
        self.finish(second, 37)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))
        self.assertEqual(self.calls("stop"), [["stop", self.calls("start")[0][1]]])

    def test_forward_termination_leaves_uncertain_vm_monitored_until_recovery(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        child = self.process("--forward", str(port), "-w", self.workspace, WAIT="guest")
        self.wait_for(child, "guest")
        self.wait_for_publication(port, True)
        name = self.sandbox()
        child.terminate()
        self.finish(child, 143)
        self.assertEqual(self.calls("stop", "delete"), [])
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "recovery", None)
        self.wait_for_publication(port, True)
        self.confirm("stop", "--force", name)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))

    def test_force_forward_shutdown_drains_active_clients_before_reopen(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        first = self.process("-f", str(port), "-w", self.workspace, WAIT="guest")
        marker = self.wait_for(first, "guest")
        name = self.sandbox()
        self.wait_for_publication(port, True)
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client, client.makefile("rb") as response:
            greeting = b"\xff" + str(port).encode()
            self.assertEqual(response.read(len(greeting)), greeting)
            self.assertEqual(self.force_stop(name, "y\n"), 0)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
            try:
                self.assertEqual(response.read(1), b"")
            except ConnectionResetError:
                pass
        second = self.process("-w", self.workspace, WAIT="exec")
        release = self.wait_for(second, "exec")
        marker.unlink()
        self.finish(first, 125)
        self.wait_for_publication(port, False)
        self.assert_boots(2, retired=1)
        self.assertEqual(len((self.home / "watchers").read_text().splitlines()), 1)
        release.unlink()
        self.finish(second, 0)

    def test_gateway_loss_cancels_pending_forward_report_and_releases_listener(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        first = self.process("-f", str(port), "-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        name = self.calls("start")[0][1]
        self.wait_for_publication(port, True)
        delay = self.home / "delay"
        delay.touch()
        self.wait_for(first, "pending")
        self.disconnect_gateway(name)
        self.wait_for_exit(int(delay.read_text()))
        self.wait_for_publication(port, False)
        marker.unlink()
        self.finish(first, 0)

    def test_concurrent_admission_cannot_see_a_half_published_reservation(self):
        reserve = persistent.reserve_id
        joining = None

        def join_during_reservation(*args):
            nonlocal joining
            reserve(*args)
            with patch("subprocess.Popen", spawn):
                joining = self.process("-w", self.workspace, OBSERVE_PROJECT_LOCK=str(self.state / "locks/admission.lock"))
            self.wait_for(joining, "contended")

        def finish_join():
            self.finish(joining, 0)
            self.assertFalse(self.calls("stop", "retire"))

        self.container.after_guest = finish_join
        with patch.object(persistent, "reserve_id", join_during_reservation):
            self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("release")), 2)
        self.assertEqual(len(self.calls("ensure")), 1)
        self.assert_boots(1)

    def test_retirement_removes_only_the_finished_workspaces_mount_routes(self):
        child, marker = self.hold_guest()
        first = self.calls("workspace-create")[0][1]["run"]["token"]
        other = self.home / "peer"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.assertEqual(self.cli("-w", other), 0)
        with persistent.state_lock("shares") as state:
            routes = persistent.read_state(state, "workspaces", "share-routes")
            self.assertEqual(set(routes), {first})
        marker.unlink()
        self.finish(child, 0)
        with persistent.state_lock("shares") as state:
            self.assertFalse(persistent.read_state(state, "workspaces", "share-routes"))

    def test_racing_first_visits_share_vm_and_only_last_exit_stops(self):
        first = self.process("ubuntu", "-w", self.workspace, WAIT="exec", NAME="first", STATUS="37")
        second = self.process("ubuntu", "-w", self.workspace, WAIT="exec", NAME="second", STATUS="1")
        a = self.wait_for(first, "first")
        b = self.wait_for(second, "second")
        self.assertEqual(len(self.calls("build", "workspace-create", "create", "start")), 3)
        name = self.sandbox()
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 2)
        a.unlink()
        self.finish(first, 37)
        self.assertEqual(self.calls("stop", "delete"), [])
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1)
        b.unlink()
        self.finish(second, 1)
        self.assert_retired(1)

    def test_termination_while_waiting_for_gateway_stops_without_a_pending_process(self):
        (self.home / "hold-network").touch()
        child = self.process("-w", self.workspace, WAIT="start")
        self.wait_for(child, "start").unlink()
        name = self.calls("start")[0][1]
        self.wait_for(child, "network-" + name)
        child.terminate()
        self.finish(child, 143)
        self.assertFalse(self.calls("exec"))
        self.assert_retired(1)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])

    def test_workspace_replacement_while_awaiting_gateway_prevents_exec(self):
        hold = self.home / "hold-network"
        hold.touch()
        child = self.process("-w", self.workspace, WAIT="start")
        self.wait_for(child, "start").unlink()
        name = self.calls("start")[0][1]
        self.wait_for(child, "network-" + name)
        self.workspace.rename(self.home / "original")
        self.workspace.mkdir()
        hold.unlink()
        _, errors = child.communicate(timeout=5)
        self.assertNotEqual(child.returncode, 0, errors)
        self.assertIn("directory", errors)
        self.assertFalse(self.calls("exec"))
        self.assert_retired(1)

    def test_missing_network_binary_does_not_start_a_managed_vm(self):
        self.create_idle_vm()
        name = self.sandbox()
        with patch("shutil.which", side_effect=lambda tool: None if tool == "sbx-network" else f"/fake/{tool}"):
            with self.assertRaisesRegex(SystemExit, "sbx-network"):
                self.cli("-w", self.workspace)
            self.assertEqual(self.cli("stop", name), 0)
        self.assert_boots(1)

    def test_only_live_ready_gateway_admits_a_guest(self):
        for reply, should_exit in (
            ("", True), ("READY", True), ("READY\n", True),
            ("ERROR\n", True), ("READY\nextra", True),
            ("ERROR\n", False), ("READY\nextra", False),
        ):
            with self.subTest(reply=reply, should_exit=should_exit):
                env = {"EXIT_NETWORK": "1"} if should_exit else {}
                child = self.process("-w", self.workspace, NETWORK_REPLY=reply, **env)
                _, errors = child.communicate(timeout=5)
                self.assertNotEqual(child.returncode, 0, errors)
                self.assertNotIn("Traceback", errors)
                self.assertIn("network", errors)
                self.assertFalse(self.calls("exec"))
                self.assert_retired(len(self.calls("start")))
                self.assertEqual(len(self.calls("start")), len(self.calls("stop")))
                self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(len(self.calls("workspace-provision")), 8)

    def write_network_policy(self, policy):
        config = self.home / ".sbx/config.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(f"network: {policy}\n")
        config.chmod(0o600)
        return config

    def write_project_config(self, text):
        config = self.workspace / ".sbx/config.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(text)
        return config

    def test_workspace_settings_directory_created_only_for_launch_and_restored_on_next_start(self):
        settings = self.workspace / ".sbx"
        with chdir(self.workspace):
            self.assertEqual(self.cli("ls"), 0)
            self.assertEqual(self.cli("build", "ubuntu"), 0)
            with self.assertRaises(SystemExit):
                self.cli("-r", "invalid")
            self.assertFalse(settings.exists())

        def check_directory(args):
            if args[0] == "start":
                self.assertTrue(settings.is_dir())
                self.assertFalse(settings.is_symlink())
                self.assertFalse(list(settings.iterdir()))

        self.container.before = check_directory
        for _ in range(2):
            self.assertEqual(self.cli("-w", self.workspace), 0)
            settings.rmdir()
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        self.assertEqual(len(self.calls("start")), 2)

    def test_workspace_settings_require_a_real_directory_even_without_config(self):
        (self.home / "calls").touch()
        settings = self.workspace / ".sbx"
        target = self.home / "outside"
        target.mkdir()
        for kind in ("link", "file"):
            if kind == "link":
                settings.symlink_to(target)
            else:
                settings.touch()
            with self.subTest(kind=kind):
                with self.assertRaises(SystemExit) as error:
                    self.cli("--no-config", "-w", self.workspace)
                self.assertIn(".sbx", str(error.exception) + self.errors.getvalue())
            settings.unlink()
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(self.calls("workspace-create", "create", "start", "exec"))

    def test_workspace_settings_replacement_during_setup_blocks_guest_access(self):
        (self.home / "calls").touch()
        for phase in ("system", "workspace-create", "start"):
            for mode in ((), ("--no-config",)):
                with self.subTest(phase=phase, mode=mode):
                    workspace = self.home / f"{phase}-{len(mode)}"
                    settings = workspace / ".sbx"
                    settings.mkdir(parents=True)

                    def replace(args):
                        if args[0] == phase:
                            settings.rename(workspace / "old")
                            settings.mkdir()

                    self.container.before = replace
                    before = len(self.calls("start"))
                    with self.assertRaisesRegex(SystemExit, "changed"):
                        self.cli(*mode, "-w", workspace)
                    self.assertEqual(len(self.calls("start")) - before, int(phase == "start"))
                    self.assertFalse(self.calls("network", "exec"))
                    self.assert_no_leases()

    def test_project_config_launch_rejects_untrusted_fields_before_setup_even_with_cli_override(self):
        alias = self.home / "alias"
        alias.symlink_to(self.workspace)
        for extra in ("env: [private-marker]", "private-marker: 1", '"\\x1bprivate-marker": ['):
            self.write_project_config(f"network: {{reverse: [9000]}}\n{extra}\n")
            with self.assertRaises(SystemExit) as error:
                self.cli("-w", alias, "-r", 8080)
            self.assertEqual(error.exception.code, 2)
            self.assertIn(".sbx/config.yaml", self.errors.getvalue())
            self.assertNotIn("private-marker", self.errors.getvalue())
            self.assertNotIn("\x1b", self.errors.getvalue())
        self.run_container.assert_not_called()

    def test_workspace_recipe_overrides_defaults_but_not_explicit_images_or_no_config(self):
        self.share_settings("default_image: claude")
        recipe = self.write_project_config("default_image: codex").with_name("Containerfile")
        recipe.write_text("FROM ubuntu:24.04\n")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertIn("workspace image", self.errors.getvalue().lower())
        self.assertIn("trust", self.errors.getvalue().lower())
        self.assertEqual(self.container.guest_commands[-1][1], ["/bin/bash"])
        recipe.write_text("FROM $INVALID")
        with self.assertRaises(SystemExit):
            self.cli("-w", self.workspace)
        self.assertIn(".sbx/Containerfile", self.errors.getvalue())
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assertEqual(self.container.guest_commands[-1][1], ["claude"])
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        self.assertEqual(self.container.guest_commands[-1][1], ["/bin/bash"])
        self.assertEqual(self.cli("--no-config", "codex", "-w", self.workspace), 0)
        self.assertEqual(self.container.guest_commands[-1][1], ["codex"])

    def test_shell_selects_the_same_image_and_rejects_invalid_workspace_recipes(self):
        def check(image, *options):
            self.assertEqual(self.cli("shell", "-w", self.workspace, *options, "--", "-c", "id"), 0)
            workload = self.calls("workspace-images")[-1][1]["workload"]
            self.assertTrue(workload["stage"].startswith(f"sbx/{image}:"), workload)
            self.assertEqual(self.calls("ensure")[-1][1]["identity"], workload["identity"])
            self.assertEqual(self.container.guest_commands[-1][1], ["/bin/bash", "-c", "id"])

        self.share_settings("default_image: claude")
        check("claude")
        recipe = self.write_project_config("default_image: codex").with_name("Containerfile")
        check("codex")
        recipe.write_text("FROM ubuntu:24.04\n")
        info = self.workspace.stat()
        check(persistent.workspace_image_name(self.workspace, info.st_dev, info.st_ino))
        recipe.write_text("FROM $INVALID")
        with self.assertRaises(SystemExit):
            self.cli("shell", "-w", self.workspace)
        self.assertIn(".sbx/Containerfile", self.errors.getvalue())
        check("claude", "claude")
        check("ubuntu", "--no-config")
        check("codex", "--no-config", "codex")

    def test_project_image_selects_the_environment_and_yields_to_cli(self):
        self.share_settings("default_image: codex\nnetwork: {default: deny, reverse: [8000]}")
        self.write_project_config("default_image: claude\nnetwork: {reverse: [9000]}")
        with self.assertRaisesRegex(SystemExit, "project.*terminal"):
            self.cli("-w", self.workspace)
        for args, command in (((), "claude"), (("ubuntu",), "/bin/bash"), (("claude",), "claude")):
            self.assertEqual(self.cli(*args, "-w", self.workspace, "-r", 8100), 0)
            self.assertEqual(self.calls("network")[-1][-1],
                             {"default": "deny", "rules": [], "reverse": [8100]})
            self.assertEqual(self.container.guest_commands[-1][1][0], command)
        first, other, resumed = [r["slot"] for _, r in self.calls("ensure")]
        self.assert_boots(3)
        self.assertNotEqual(first, resumed)
        self.assertNotEqual(first, other)

    def test_project_share_fields_replace_only_supplied_keys_and_lists(self):
        os.environ.pop("SSH_AUTH_SOCK", None)
        for path in (".ssh/known_hosts", ".claude/CLAUDE.md", ".claude/settings.json", ".codex/AGENTS.md",
                     ".claude/skills/write/SKILL.md", ".claude/skills/skip/SKILL.md", ".agents/skills/skip/SKILL.md"):
            self.share_file(path)
        self.share_settings("ssh: {known_hosts: false, forward_agent: true}\n"
                            "claude: {instructions: false, skills: [skip]}\n"
                            "codex: {instructions: false, skills: [skip]}")
        project = self.write_project_config("ssh: {forward_agent: false}\nclaude: {settings: true, skills: [write]}\n"
                                            "codex: {skills: []}")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1], files=[".claude/settings.json"],
                                directories=[".claude/skills/write"])
        self.assertEqual(self.cli("codex", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1])
        project.write_text("ssh: {forward_agent: false}\nclaude: {}")
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.assert_share_flags(self.calls("workspace-create", "create")[-1], directories=[".claude/skills/skip"])
        project.write_text("ssh: {forward_agent: false}\nclaude: {rules: true}")
        with self.assertRaisesRegex(SystemExit, "claude.rules"):
            self.cli("claude", "-w", self.workspace)

    def test_project_agent_forwarding_is_bound_to_each_run(self):
        path = self.listen_agent()
        self.share_settings("ssh: {known_hosts: false}")
        self.share_file(".ssh/known_hosts")
        project = self.write_project_config("ssh: {forward_agent: true}")
        sockets = self.observe_start_sockets()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(sockets, [path])
        create, = self.calls("workspace-create", "create")
        self.assertTrue(create[1]["ssh"])
        self.assertFalse(create[1]["mounts"])
        project.write_text("ssh: {}")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertFalse(self.calls("workspace-create", "create")[-1][1]["ssh"])

    def test_project_process_values_merge_before_import_and_refresh_on_join(self):
        self.build_process_probe('printf "%s:%s:%s:%s:" "$MODE" "$KEEP" "${EMPTY-unset}" "${IMPORT-unset}"\n'
                                 '/usr/bin/git config --get user.name\n/usr/bin/git config --get user.email')
        first = self.process("studio", "-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        try:
            os.environ.pop("MODE", None)
            os.environ["IMPORT"] = "imported-marker"
            self.share_settings("env: [MODE, KEEP=global-marker, EMPTY=old, IMPORT=ignored]\n"
                                "git: {user: {name: Global, email: global@example.invalid}}")
            project = self.write_project_config("env: [MODE=project-marker, EMPTY=, IMPORT]\ngit: {}")
            self.assertEqual(self.studio_process(),
                             "project-marker:global-marker::imported-marker:Global\nglobal@example.invalid\n")
            project.write_text("env: []\ngit: {user: {name: Project, email: project@example.invalid}}")
            os.environ["MODE"] = "unused-marker"
            self.assertEqual(self.studio_process(), "image:original:unset:unset:Project\nproject@example.invalid\n")
            self.assert_process_values_private("project-marker", "global-marker", "imported-marker",
                                               "global@example.invalid", "project@example.invalid")
            self.assertEqual(len(self.calls("start")), 1)
        finally:
            marker.unlink()
            self.finish(first, 0)

    def test_project_missing_import_names_the_effective_source_before_setup(self):
        self.container.on_guest = Mock(return_value=0)
        os.environ.pop("MISSING_IMPORT", None)
        for host, project, source in (("[MISSING_IMPORT]", "[MODE=private-marker]", "~/.sbx/config.yaml"),
                                      ("[MISSING_IMPORT=private-marker]", "[MISSING_IMPORT]", ".sbx/config.yaml")):
            self.share_settings(f"env: {host}")
            self.write_project_config(f"env: {project}")
            with self.subTest(source=source):
                with self.assertRaises(SystemExit) as error:
                    self.cli("-w", self.workspace)
                self.assertEqual(error.exception.code, 2)
                self.assertIn("MISSING_IMPORT", self.errors.getvalue())
                self.assertIn(f"from {source}", self.errors.getvalue())
                self.assertNotIn("private-marker", self.errors.getvalue())
                self.run_container.assert_not_called()

    def test_project_config_accepts_the_full_schema_without_saving_it_as_network_state(self):
        self.write_project_config(
            "default_image: ubuntu\ntrust_host_cas: true\nenv: [MODE=private-marker]\n"
            "git: {user: {name: Example, email: a@example.invalid}}\nssh: {forward_agent: false}\n"
            "claude: {settings: true, sessions: true, skills: [review]}\ncodex: {instructions: true}\n"
            "network: {rules: []}"
        )
        def inspect_network(*args):
            record, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
            network = json.loads(record.read_text())["network"]
            self.assertEqual(network["project"], {"rules": []})
            self.assertIsNone(network["source"])
            return 0

        self.container.on_guest = inspect_network
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
        self.assert_process_values_private("private-marker", "a@example.invalid")

    def test_project_config_validates_each_file_before_overrides(self):
        for invalid, override in (
            ("default_image: ls", "default_image: ubuntu"),
            ("trust_host_cas: 1", "trust_host_cas: false"),
            ("env: [MODE, MODE=private-marker]", "env: []"),
            ("git: {user: {name: private-marker}}", "git: {user: {name: X, email: y}}"),
            ("git: {user: {name: ' ', email: y}}", "git: {}"),
            ("ssh: {forward_agent: null}", "ssh: {forward_agent: false}"),
            ("claude: {skills: [foo, FOO]}", "claude: {skills: []}"),
            ("codex: {instructions: 0}", "codex: {instructions: true}"),
        ):
            for host, project, source in ((invalid, override, "~/.sbx/config.yaml"),
                                          (override, invalid, ".sbx/config.yaml")):
                with self.subTest(invalid=invalid, source=source):
                    self.share_settings(host)
                    self.write_project_config(project)
                    with self.assertRaises(SystemExit) as error:
                        self.cli("ubuntu", "-w", self.workspace)
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn(f"cannot load {source}", self.errors.getvalue())
                    self.assertNotIn("private-marker", self.errors.getvalue())
        self.run_container.assert_not_called()

    def test_project_config_launch_validates_both_networks_before_overrides(self):
        for host, project, source in (
            ("{default: invalid}", "{default: deny}", "~/.sbx/config.yaml"),
            ("{rules: [{allow: private-marker}]}", "{rules: []}", "~/.sbx/config.yaml"),
            ("{reverse: [80]}", "{reverse: []}", "~/.sbx/config.yaml"),
            ("{default: deny}", "{reverse: [80]}", ".sbx/config.yaml"),
            ("{}", "{rules: [{deny: private-marker}]}", ".sbx/config.yaml"),
        ):
            with self.subTest(host=host, project=project):
                self.write_network_policy(host)
                self.write_project_config(f"network: {project}")
                with self.assertRaises(SystemExit) as error:
                    self.cli("-w", self.workspace, "-r", 8080)
                self.assertEqual(error.exception.code, 2)
                self.assertIn(f"cannot load {source}", self.errors.getvalue())
                self.assertNotIn("private-marker", self.errors.getvalue())
        self.run_container.assert_not_called()

    def test_project_egress_reaches_gateway_without_mac_network_or_reverse_ports(self):
        for host in (None, "env: []"):
            if host is not None:
                config = self.home / ".sbx/config.yaml"
                config.parent.mkdir(exist_ok=True)
                config.write_text(host)
                config.chmod(0o600)
            for project, expected in (
                ("{default: deny}", {"default": "deny", "rules": []}),
                ("{rules: [{deny: 10.0.0.2}]}", {"default": "allow", "rules": [{"deny": "10.0.0.2"}]}),
            ):
                with self.subTest(host=host, project=project):
                    self.write_project_config(f"network: {project}")
                    self.assertEqual(self.cli("-w", self.workspace), 0)
                    self.assertEqual(self.calls("network")[-1][3:], ["--policy", expected])

    def test_project_egress_combined_with_mac_reverse_ports_must_fit_gateway_limit(self):
        self.write_network_policy(f"{{reverse: {list(range(10000, 14500))}}}")
        rules = "".join(f" - deny: 10.0.{i // 256}.{i % 256}\n" for i in range(2000))
        self.write_project_config(f"network:\n rules:\n{rules}")
        with self.assertRaises(SystemExit) as error:
            self.cli("-w", self.workspace)
        self.assertEqual(error.exception.code, 2)
        self.assertIn("64 KiB", self.errors.getvalue())
        self.run_container.assert_not_called()
        self.assertEqual(self.cli("-w", self.workspace, "-r", 8080), 0)
        self.assertEqual(self.calls("network")[-1][-1]["reverse"], [8080])

    def test_project_config_launch_does_not_echo_untrusted_paths_on_io_errors(self):
        with patch("sbx.workspace.launch.load_project_defaults", side_effect=OSError("\x1bprivate-marker")):
            with self.assertRaises(SystemExit):
                self.cli("-w", self.workspace)
        self.assertIn(".sbx/config.yaml", self.errors.getvalue())
        self.assertNotIn("private-marker", self.errors.getvalue())
        self.run_container.assert_not_called()

    def test_project_config_launch_skips_build_no_config_and_other_directories(self):
        self.write_project_config("network: {default: deny}")
        with chdir(self.workspace):
            self.assertEqual(self.cli("build", "ubuntu"), 0)
            self.assertEqual(self.cli("--no-config", "-r", 8080), 0)
            self.assertEqual(self.calls("network")[-1][-1], {"default": "allow", "rules": [], "reverse": [8080]})
            child = self.workspace / "child"
            child.mkdir()
            self.assertEqual(self.cli("-w", child), 0)
            self.assertNotIn("--policy", self.calls("network")[-1])
            self.write_project_config("network: {default: invalid}")
            self.assertEqual(self.cli("build", "ubuntu"), 0)
            self.assertEqual(self.cli("--no-config"), 0)
            self.assertEqual(self.cli("-w", child), 0)

    def test_project_approval_requires_terminal_input_and_visible_stderr(self):
        self.write_network_policy("{default: deny, reverse: [8000]}")
        self.write_project_config("network: {reverse: [9000]}")
        for input_tty, error_tty in ((True, False), (False, True)):
            answer = io.StringIO("yes\n")
            answer.isatty = lambda: input_tty
            with patch("sys.stdin", answer), self.assertRaisesRegex(SystemExit, "project.*terminal"):
                self.cli("-w", self.workspace, is_terminal=error_tty)
            self.assertEqual(answer.tell(), 0)
        self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec", "stop", "delete"))

    def test_project_approval_displays_grants_before_a_default_no_each_start(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        self.write_network_policy("{default: deny, rules: [{allow: 10.1.2.3}], reverse: [8000]}")
        self.write_project_config(f"network: {{forward: [{port}], reverse: [8000, 9000]}}")

        def approve():
            prompt = self.errors.getvalue()
            self.assertIn(str(self.workspace), prompt)
            self.assertIn(".sbx/config.yaml", prompt)
            self.assertRegex(prompt, rf"(?i)forward.*\b{port}\b.*local.*guest")
            self.assertRegex(prompt, r"(?i)reverse.*\b9000\b.*guest.*127\.0\.0\.1.*deny")
            self.assertNotRegex(prompt, r"(?i)reverse.*\b8000\b")
            self.assertIn("[y/N]", prompt)
            self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "network"), before)
            return "yes\n"

        for index in range(3):
            before = self.calls("workspace-create", "create", "start", "exec", "network") if index else []
            for answer in ("", "\n", "n\n", "y"):
                with self.assertRaisesRegex(SystemExit, "cancelled"):
                    self.launch_with_answers([answer], is_first_start=index == 0)
                self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "network"), before)
            self.assertEqual(self.launch_with_answers([approve], is_first_start=index == 0), 0)
            self.assertEqual(self.calls("network")[-1][-1], {
                "default": "deny", "rules": [{"allow": "10.1.2.3"}], "reverse": [8000, 9000],
            })
            self.assertIn(f"127.0.0.1:{port}", self.errors.getvalue())
        self.assertEqual(len(self.calls("workspace-create", "create")), 3)
        self.assertEqual(len(self.calls("start")), 3)

    def test_project_port_denial_on_stopped_disk_does_not_create_project_history(self):
        self.assertEqual(self.cli("claude", "-w", self.workspace), 0)
        self.write_project_config("claude: {sessions: true}\nnetwork: {reverse: [9000]}")
        with self.assertRaises(SystemExit) as refusal:
            self.launch_with_answers(["\n"], "claude")
        self.assertFalse((self.home / ".claude/projects").exists())
        self.assertIn("cancelled", str(refusal.exception))
        self.assertEqual(len(self.calls("start")), 1)

    def test_project_approval_display_fails_without_consuming_consent(self):
        self.write_project_config("network: {reverse: [9000]}")

        def write(text):
            if "9000" not in text:
                return len(text)
            if broken:
                raise OSError("private-marker")
            return len(text) - 1

        for broken in (False, True):
            answer = io.StringIO("yes\n")
            with (
                patch("sys.argv", ["sbx", "-w", str(self.workspace)]),
                patch("subprocess.Popen", self.container.client),
                patch("sys.stdin", answer), patch.object(answer, "isatty", return_value=True),
                redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
                patch.object(errors, "write", side_effect=write), self.assertRaises(SystemExit) as failure,
            ):
                sbx.main()
            self.assertNotIn("private-marker", str(failure.exception))
            self.assertEqual(answer.tell(), 0)
            self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))

    def test_project_preapproved_uses_host_subset_or_cli_and_preserves_private_config_checks(self):
        host = self.write_network_policy("{default: deny, forward: [3000], reverse: [8000, 8001]}")
        self.write_project_config("network: {forward: [], reverse: [8001]}")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("network")[-1][-1], {"default": "deny", "rules": [], "reverse": [8001]})
        self.write_project_config("network: {forward: [], reverse: [9000, 9001]}")
        self.assertEqual(self.cli("-w", self.workspace, "-r", 9000), 0)
        self.assertEqual(self.calls("network")[-1][-1], {"default": "deny", "rules": [], "reverse": [9000]})
        self.assertFalse((self.home / "watchers").exists())
        host.chmod(0o644)
        with self.assertRaises(SystemExit):
            self.cli("-w", self.workspace, "-r", 9000)
        self.assertIn("private", self.errors.getvalue())
        self.assertEqual(len(self.calls("start")), 2)

    def test_configured_ports_are_replaced_independently_and_skipped_with_no_config(self):
        default, explicit = self.available_port(), self.available_port()
        (self.home / "listening").write_text(f"{default} {explicit}")
        self.write_network_policy(f"{{default: deny, rules: [{{allow: 10.1.2.3}}], "
                                  f"forward: [{default}], reverse: [4321, 4321]}}")
        deny = {"default": "deny", "rules": [{"allow": "10.1.2.3"}]}
        for args, active, policy in (
            (("-r", 5432), default, {**deny, "reverse": [5432]}),
            (("--forward", explicit), explicit, {**deny, "reverse": [4321]}),
            (("--no-config", "-f", explicit, "-r", 5432), explicit,
             {"default": "allow", "rules": [], "reverse": [5432]}),
        ):
            def check_ports(command):
                if command[:2] == ["exec", "-it"]:
                    self.wait_for_publication(active, True)
                    self.wait_for_publication(explicit if active == default else default, False)

            self.container.before = check_ports
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args, "-w", self.workspace), 0)
                self.assertEqual(self.calls("network")[-1][3:], ["--policy", policy])
                self.wait_for_publication(active, False)

    def test_reverse_ports_are_visible_on_terminals_including_joins(self):
        self.write_network_policy("{reverse: [8000]}")
        with patch.dict(os.environ, NO_COLOR="1"):
            self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 0)
            self.assertIn("host.sbx:8000", self.errors.getvalue())
            first = self.process("-r", "8080", "-w", self.workspace, WAIT="exec")
            marker = self.wait_for(first, "exec")
            try:
                self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 0)
                receipt = self.errors.getvalue()
                self.assertIn("host.sbx:8080", receipt)
                self.assertNotIn("host.sbx:8000", receipt)
                self.assertNotIn("Listening", receipt)
            finally:
                marker.unlink()
                self.finish(first, 0)

    def test_reverse_ports_use_the_gateway_without_guest_environment_changes(self):
        self.assertEqual(self.cli("-r", 65535, "-w", self.workspace, "--reverse=1024", "-r", 65535), 0)
        flag, policy = self.calls("network")[-1][3:]
        self.assertEqual(flag, "--policy")
        self.assertCountEqual(policy.pop("reverse"), [1024, 65535])
        self.assertEqual(policy, {"default": "allow", "rules": []})
        for command in self.calls("exec"):
            self.assertNotIn("--env", command)

    def assert_no_network_action(self):
        self.assertFalse(self.calls("stop", "delete"))
        for action in ("start", "network"):
            self.assertEqual(len(self.calls(action)), 1, action)
        self.assert_single_guest()

    def test_network_change_redirected_requires_a_terminal_without_reading_consent(self):
        self.hold_guest()
        for input_tty, error_tty in ((True, False), (False, True)):
            terminal = io.StringIO("1\ny\n")
            terminal.isatty = lambda: input_tty
            with self.subTest(input_tty=input_tty), patch("sys.stdin", terminal):
                with self.assertRaisesRegex(SystemExit, "network.*terminal"):
                    self.cli("-r", 8000, "-w", self.workspace, is_terminal=error_tty)
                self.assertEqual(terminal.tell(), 0)
        self.assert_no_network_action()

    def launch_with_answers(self, answers, *args, is_first_start=False):
        replies = iter(answers)
        state = self.home / ".sbx/state"
        if not is_first_start:
            lock, = state.glob("locks/project-*.lock")

        def read_answer():
            for path in state.glob("locks/*.lock") if is_first_start else [lock]:
                with path.open() as competitor:
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            answer = next(replies)
            return answer() if callable(answer) else answer

        terminal = io.StringIO()
        terminal.isatty = lambda: True
        terminal.readline = read_answer
        with patch("sys.stdin", terminal), patch.dict(os.environ, NO_COLOR="1"):
            return self.cli("-w", self.workspace, *args, is_terminal=True)

    def test_project_race_competing_start_invalidates_approval_without_joining_or_stopping_it(self):
        self.write_project_config("network: {reverse: [9000]}")

        def compete():
            nonlocal peer, marker, before
            with patch("subprocess.Popen", spawn):
                peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
                marker = self.wait_for(peer, "guest")
            before = self.calls("start", "stop", "network", "exec")
            return "y\n"

        for is_first in (True, False):
            peer = marker = before = None
            with self.assertRaisesRegex(SystemExit, "changed"):
                self.launch_with_answers([compete], is_first_start=is_first)
            self.assertEqual(self.calls("start", "stop", "network", "exec"), before)
            marker.unlink()
            self.finish(peer, 0)

    def test_project_race_source_changes_during_start_approval_abort_before_creation(self):
        for source in ("host", "project"):
            host = self.write_network_policy("{default: deny}")
            project = self.write_project_config("network: {forward: [], reverse: [9000]}")

            def approve():
                if source == "host":
                    host.write_text("network: {default: allow}")
                else:
                    project.write_text("network: {forward: [], reverse: [9001]}")
                return "y\n"

            with self.assertRaisesRegex(SystemExit, "changed"):
                self.launch_with_answers([approve], is_first_start=True)
            self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))

    def test_settings_change_without_network_blocks_setup_even_if_masked(self):
        (self.home / "calls").touch()
        for source in ("project", "host", "masked host"):
            host = self.share_settings("env: [MODE=original]" if source == "masked host" else "")
            project = self.write_project_config("env: []" if source == "masked host" else "")

            def change(args):
                if args[0] == "system":
                    if source == "project":
                        project.write_text("default_image: codex")
                    else:
                        host.write_text("env: [MODE=late-value]")

            with self.subTest(source=source):
                self.container.before = change
                before = self.calls("build", "workspace-create", "create", "start", "exec")
                with self.assertRaisesRegex(SystemExit, "settings changed"):
                    self.cli("ubuntu", "-w", self.workspace)
                self.assertEqual(self.calls("build", "workspace-create", "create", "start", "exec"), before)

    def test_project_race_non_network_change_invalidates_port_approval(self):
        project = self.write_project_config("network: {reverse: [9000]}")

        def approve():
            project.write_text("network: {reverse: [9000]}\nssh: {forward_agent: true}")
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "settings changed"):
            self.launch_with_answers([approve], is_first_start=True)
        self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))

    def test_project_race_change_during_creation_blocks_start(self):
        project = self.write_project_config("network: {reverse: [9000]}")

        def change(args):
            if args[0] == "workspace-create":
                project.unlink()

        self.container.before = change
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["yes\n"], is_first_start=True)
        self.assertFalse(project.exists())
        self.assertFalse(self.calls("start", "network", "exec"))

    def test_project_race_change_during_start_blocks_gateway_and_guest(self):
        config = self.write_project_config("network: {reverse: [9000]}")

        def change(args):
            if args[0] == "start":
                config.write_text("network: {reverse: [9001]}")

        self.container.before = change
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["y\n"], is_first_start=True)
        self.assertIn("9001", config.read_text())
        self.assertFalse(self.calls("network", "exec"))
        self.assertEqual(len(self.calls("stop", "delete")), 2)

    def test_project_race_new_request_during_join_cannot_bypass_mismatch_check(self):
        self.hold_guest()

        def introduce_project(args):
            if args[0] == "workspace-verify" and "workload" in args[1]:
                self.write_project_config("network: {reverse: [9000]}")

        self.container.before = introduce_project
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli("-w", self.workspace)
        self.assert_no_network_action()

    def test_project_join_inherits_active_ports_without_first_start_consent(self):
        self.write_project_config("network: {reverse: [9000]}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 0)
        self.assertIn("host.sbx:8080", self.errors.getvalue())
        self.assertNotIn("9000", self.errors.getvalue())
        self.assertEqual(len(self.calls("network")), 1)

    def test_project_egress_masks_mac_changes_but_still_requires_review(self):
        host = self.write_network_policy("{default: allow, rules: [{deny: 10.1.2.3}]}")
        self.write_project_config("network: {default: deny, rules: []}")
        self.hold_guest()
        host.write_text("network: {default: deny, rules: [{allow: 10.1.2.4}]}")
        with self.assertRaisesRegex(SystemExit, "network.*terminal"):
            self.cli("-w", self.workspace)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"])
        preview = self.errors.getvalue()
        self.assertRegex(preview, "(?i)effective.*unchanged")
        self.assertIn("-Outbound default: allow", preview)
        self.assertIn("+Outbound default: deny", preview)
        self.assertIn("-Outbound: deny 10.1.2.3", preview)
        self.assertIn("+Outbound: allow 10.1.2.4", preview)
        self.assert_no_network_action()

    def test_project_egress_preview_distinguishes_omissions_from_explicit_settings(self):
        self.write_network_policy("{default: deny}")
        project = self.write_project_config("network: {default: deny, rules: []}")
        self.hold_guest()
        project.write_text("network: {}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["3\n"])
        preview = self.errors.getvalue()
        self.assertRegex(preview, "(?i)effective.*unchanged")
        self.assertIn(".sbx/config.yaml", preview)
        self.assertIn("-Outbound default: deny", preview)
        self.assertRegex(preview, r"(?im)^-.*rules.*(empty|none|\[\])")
        project.write_text("network: {rules: [{allow: 10.1.2.4}]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"])
        effective, _, configured = self.errors.getvalue().partition(".sbx/config.yaml at start")
        self.assertIn("+Outbound: allow 10.1.2.4", effective)
        self.assertIn("+Outbound: allow 10.1.2.4", configured)
        self.assertNotIn("-Outbound default: deny", effective)
        self.assertIn("-Outbound default: deny", configured)
        self.assert_no_network_action()

    def test_project_join_exposes_masked_changes_and_distinguishes_clears_from_omissions(self):
        config = self.write_project_config("network: {forward: [], reverse: [9000]}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        config.write_text("network: {reverse: [9001]}")
        with self.assertRaisesRegex(SystemExit, "network.*terminal"):
            self.cli("-w", self.workspace, "-r", 8080)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"], "-r", 8080)
        preview = self.errors.getvalue()
        self.assertRegex(preview, "(?i)effective.*unchanged")
        self.assertIn(".sbx/config.yaml", preview)
        self.assertRegex(preview, r"(?im)^-.*reverse.*9000")
        self.assertRegex(preview, r"(?im)^\+.*reverse.*9001")
        self.assertRegex(preview, r"(?im)^-.*forward.*(empty|none|\[\])")
        self.assertNotRegex(preview, r"(?m)^[+-].*8080")
        config.unlink()
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["3\n"], "-r", 8080)
        self.assertRegex(self.errors.getvalue(), r"(?im)^-.*reverse.*9000")
        self.assert_no_network_action()

    def restart_answers(self, answer, check_prompt):
        offset = self.errors.tell()
        yield "1\n"
        prompt = self.errors.getvalue()[offset:]
        self.assertIn("[y/N]", prompt)
        check_prompt(prompt)
        yield answer

    def test_project_restart_only_the_second_step_grants_access_not_continue_or_cancel(self):
        self.write_network_policy("{default: deny}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        self.write_project_config("network: {reverse: [9000]}")
        self.assertEqual(self.launch_with_answers(["2\n"]), 0)
        preview = self.errors.getvalue()
        with self.assertRaisesRegex(SystemExit, "network.*terminal"):
            self.cli("-w", self.workspace)
        self.assertRegex(preview, r"(?im)^-.*reverse.*8080")
        self.assertRegex(preview, r"(?im)^\+.*reverse.*9000")
        self.assertNotIn("[y/N]", preview)
        self.assertIn("host.sbx:8080", preview)
        self.assertNotIn("host.sbx:9000", preview)
        before = self.calls("start", "stop", "network", "exec")

        def check_grant(prompt):
            self.assertIn(str(self.workspace), prompt)
            self.assertIn(".sbx/config.yaml", prompt)
            self.assertRegex(prompt, r"(?i)reverse.*\b9000\b.*guest.*127\.0\.0\.1.*deny")
            self.assertIn("unsaved", prompt)
            self.assertEqual(self.calls("start", "stop", "network", "exec"), before)

        grant = Mock(side_effect=check_grant)
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(self.restart_answers("\n", grant))
        grant.assert_called_once()
        self.assertEqual(self.calls("start", "stop", "network", "exec"), before)
        grant.reset_mock()
        self.assertEqual(self.launch_with_answers(self.restart_answers("y\n", grant)), 0)
        grant.assert_called_once()
        self.assertEqual(self.calls("network")[-1][-1], {"default": "deny", "rules": [], "reverse": [9000]})
        self.assert_boots(2)

    def test_project_egress_changes_apply_only_on_confirmed_restart_with_fresh_grants(self):
        self.write_network_policy("{default: deny, reverse: [8000]}")
        project = self.write_project_config("network: {default: allow, rules: [{deny: 10.1.2.3}], reverse: [9000]}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 0)
        self.assertIn("host.sbx:8080", self.errors.getvalue())
        self.assertEqual(self.calls("network")[-1][-1], {
            "default": "allow", "rules": [{"deny": "10.1.2.3"}], "reverse": [8080],
        })
        project.write_text("network: {default: deny, rules: [{allow: 10.1.2.4}], reverse: [8000, 9000]}")
        record, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = record.read_bytes()
        self.assertEqual(self.launch_with_answers(["2\n"]), 0)
        self.assertIn("host.sbx:8080", self.errors.getvalue())
        self.assertNotIn("[y/N]", self.errors.getvalue())
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["1\n", "\n"])
        self.assertEqual(record.read_bytes(), original)
        self.assertFalse(self.calls("stop"))
        self.assertEqual(len(self.calls("network")), 1)

        def check_grant(prompt):
            self.assertRegex(prompt, r"(?i)reverse.*\b9000\b")
            self.assertNotRegex(prompt, r"(?i)reverse.*\b8000\b")
            self.assertIn("unsaved", prompt)

        self.assertEqual(self.launch_with_answers(self.restart_answers("yes\n", check_grant)), 0)
        self.assertEqual(self.calls("network")[-1][-1], {
            "default": "deny", "rules": [{"allow": "10.1.2.4"}], "reverse": [8000, 9000],
        })
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        self.assertEqual(len(self.calls("network")), 2)

    def test_project_restart_broken_grant_display_cannot_authorize_a_stop(self):
        self.hold_guest()
        self.write_project_config("network: {reverse: [9000]}")

        def write(text):
            if part in text:
                raise OSError("private-marker")
            return len(text)

        for part, consumed in (("Continue", ""), ("[y/N]", "1\n")):
            answer = io.StringIO("1\ny\n")
            with (
                patch("sys.argv", ["sbx", "-w", str(self.workspace)]), patch("subprocess.Popen", self.container.client),
                patch("sys.stdin", answer), patch.object(answer, "isatty", return_value=True),
                redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
                patch.object(errors, "write", side_effect=write), self.assertRaises(SystemExit) as failure,
            ):
                sbx.main()
            self.assertEqual(answer.tell(), len(consumed))
            self.assertNotIn("private-marker", str(failure.exception))
            self.assert_no_network_action()

    def test_project_restart_revalidates_changes_after_consent_and_peer_proof(self):
        self.hold_guest()
        config = self.write_project_config("network: {reverse: [9000]}")

        def change():
            config.write_text("network: {reverse: [9001]}")
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["1\n", change])
        self.assert_no_network_action()

        def change_during_proof(args):
            if args[0] == "status":
                change()

        config.write_text("network: {reverse: [9000]}")
        self.container.before = change_during_proof
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["1\n", "y\n"], "-r", 8080)
        self.assertIn("9001", config.read_text())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("start")), 1)

    def test_project_restart_masked_change_during_stop_leaves_the_disk_idle(self):
        self.assert_restart_aborts_after_stop(
            lambda: self.write_project_config("network: {reverse: [9000]}"), "settings changed",
        )

    def test_network_change_preview_compares_running_to_fresh_start_and_defaults_to_cancel(self):
        config = self.write_network_policy("{rules: [{deny: 10.1.2.3}]}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        config.write_text("network: {default: deny, rules: [{allow: 10.1.2.4}]}")
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_bytes()
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["\n"], "-f", 3000)
        preview = self.errors.getvalue()
        for detail in ("running", "after restart", "access", "until", "stop",
                       "Restart Workspace and apply changes", "Continue with current settings", "Cancel"):
            self.assertIn(detail.lower(), preview.lower())
        self.assertIn("active processes: 1", preview.partition("Restart Workspace")[0].lower())
        self.assertRegex(preview, r"(?im)^-.*reverse.*\b8080\b")
        self.assertRegex(preview, r"(?im)^\+.*forward.*\b3000\b")
        self.assertRegex(preview, r"(?im)^-.*default.*\ballow\b")
        self.assertRegex(preview, r"(?im)^\+.*default.*\bdeny\b")
        self.assertRegex(preview, r"(?im)^-.*deny.*10\.1\.2\.3\b")
        self.assertRegex(preview, r"(?im)^\+.*allow.*10\.1\.2\.4\b")
        self.assertEqual(original, project.read_bytes())
        self.assert_no_network_action()

    def test_network_change_order_only_diff_identifies_individual_outbound_rules(self):
        config = self.write_network_policy("{rules: [{deny: 10.1.2.3}, {allow: 10.1.2.4}]}")
        self.hold_guest()
        config.write_text("network: {rules: [{allow: 10.1.2.4}, {deny: 10.1.2.3}]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers([""])
        preview = self.errors.getvalue().lower()
        self.assertNotIn("unchanged", preview)

        def signed_rules(sign):
            return [
                rule for line in preview.splitlines() if line.startswith(sign)
                for rule in re.findall(r"\b(allow|deny)\b\W+([\d./]+)\b", line)
            ]

        deny = ("deny", "10.1.2.3")
        allow = ("allow", "10.1.2.4")
        removed = signed_rules("-")
        self.assertIn(removed, ([deny], [allow], [deny, allow]))
        self.assertEqual(signed_rules("+"), removed[::-1])

    def test_network_change_masked_by_cli_reports_source_only_drift(self):
        config = self.write_network_policy("{reverse: [7000]}")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        config.write_text("network: {reverse: [7001]}")
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.launch_with_answers(["3\n"], "-r", 8080)
        preview = self.errors.getvalue()
        self.assertRegex(preview, "(?i)effective.*unchanged")
        self.assertRegex(preview, "(?m)^-.*7000")
        self.assertRegex(preview, r"(?m)^\+.*7001")
        self.assertNotRegex(preview, "(?m)^[+-].*8080")
        self.assert_no_network_action()

    def test_network_change_confirmation_is_separate_visible_and_defaults_to_no(self):
        self.hold_guest()
        name = self.sandbox()
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_bytes()

        def check_warning(prompt):
            for detail in (name, "ubuntu", self.workspace.name, "active processes: 1", "end all processes",
                           "background processes", "unsaved", "discard", "new settings", "one new process"):
                self.assertIn(detail.lower(), prompt.lower())
            self.assertNotRegex(prompt, r"\bVMs?\b")
            self.assertRegex(prompt.lower(), r"after stopping.*fail|fail.*after stopping")

        def interrupt():
            raise SystemExit(130)

        for answer in ("n\n", "", "\n", "y", "maybe\n", interrupt):
            with self.subTest(answer=answer):
                warning = Mock(side_effect=check_warning)
                with self.assertRaises(SystemExit) as failure:
                    self.launch_with_answers(self.restart_answers(answer, warning), "-r", 8080)
                warning.assert_called_once()
                if answer is interrupt:
                    self.assertEqual(failure.exception.code, 130)
        self.assertEqual(original, project.read_bytes())
        self.assert_no_network_action()

    def test_network_change_incomplete_prompt_cannot_consume_consent(self):
        self.hold_guest()
        for part, consumed in (("Continue", ""), ("[y/N]", "1\n")):
            answer = io.StringIO("1\ny\n")
            with (
                self.subTest(part=part), patch("sys.argv", ["sbx", "-w", str(self.workspace), "-r", "8080"]),
                patch("subprocess.Popen", self.container.client),
                patch("sys.stdin", answer), patch.object(answer, "isatty", return_value=True),
                redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=True),
                patch.object(errors, "write", side_effect=lambda text: len(text) - int(part in text)),
                self.assertRaises(SystemExit),
            ):
                sbx.main()
            self.assertEqual(answer.tell(), len(consumed))
        self.assert_no_network_action()

    def test_network_change_continue_keeps_both_running_directions_and_policy(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        peer = self.process("-w", self.workspace, "-f", str(port), "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        self.wait_for_publication(port, True)
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_bytes()
        self.write_network_policy("{default: deny, reverse: [9090]}")
        self.container.status = 37
        self.assertEqual(self.launch_with_answers(["2\n"], "-f", self.available_port()), 37)
        progress = self.errors.getvalue()
        self.assertIn(f"127.0.0.1:{port}", progress)
        self.assertIn("host.sbx:8080", progress)
        self.assertNotIn("host.sbx:9090", progress)
        self.assertNotIn("[y/N]", progress)
        self.wait_for_publication(port, True)
        self.assertEqual(project.read_bytes(), original)
        self.assertEqual(len(self.calls("network", "start", "stop", "delete")), 2)
        with self.assertRaisesRegex(SystemExit, "network"):
            self.cli("-w", self.workspace)

    def test_mount_review_continue_with_additions_uses_only_current_access_and_new_process_inputs(self):
        self.share_file("notes")
        self.share_settings("share: [~/notes]")
        peer = self.process("-w", self.workspace, "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_bytes()
        known = self.share_file(".ssh/known_hosts")
        self.share_file("extra")
        self.write_project_config("share: [~/extra, ~/notes]\nenv: [MODE=next]\nnetwork: {reverse: [9000]}")

        def on_guest(command, env):
            with spawn(command, env=env, cwd=self.workspace) as child:
                return child.wait(timeout=5)

        self.container.on_guest = on_guest
        script = '[[ $MODE == next && $1 == "two words" ]] && exit 37'
        self.assertEqual(self.launch_with_answers(["2\n"], "--", "-c", script, "probe", "two words"), 37)
        preview = self.errors.getvalue()
        self.assertIn("Continue with current settings", preview)
        self.assertIn("+Reverse TCP 9000", preview)
        self.assertIn(str(known), preview)
        self.assertRegex(preview, r"(?m)^\+.*file.*read-only.*extra.*/home/sandbox/extra")
        self.assertNotIn("[y/N]", preview)
        self.assertNotIn("private-marker", preview)
        self.assertIn("host.sbx:8080", preview)
        self.assertNotIn("host.sbx:9000", preview)
        self.assertEqual(project.read_bytes(), original)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("workspace-create", "create")), 1)
        self.assertEqual(len(self.calls("network")), 1)

    def test_network_change_unsafe_trust_has_no_continue_or_restart_offer(self):
        anchor = self.enable_roots()
        self.hold_guest()

        def revoke(args):
            if args[0] == "workspace-verify" and "workload" in args[1]:
                anchor.unlink(missing_ok=True)

        self.container.before = revoke
        with self.assertRaisesRegex(SystemExit, "stale trust"):
            self.launch_with_answers(["2\n"], "-r", 8080)
        self.assertNotIn("Continue", self.errors.getvalue())
        self.assert_no_network_action()

    def test_network_change_unsafe_stage_has_no_continue_or_restart_offer(self):
        self.hold_guest()
        stage = self.calls("workspace-create", "create")[0][1]["generation"]["stage"]
        (self.home / ("tag-" + stage.replace("/", "-"))).unlink()
        with self.assertRaises(SystemExit):
            self.launch_with_answers(["2\n"], "-r", 8080)
        self.assertNotIn("Continue", self.errors.getvalue())
        self.assert_no_network_action()

    def test_network_change_restart_drains_services_and_starts_one_process_on_a_fresh_workspace(self):
        port = self.available_port()
        (self.home / "listening").write_text(str(port))
        peer = self.process("-w", self.workspace, "-f", str(port), "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        self.wait_for_publication(port, True)
        name = self.calls("start")[0][1]
        state = self.home / ".sbx/state"
        lock, = state.glob("locks/project-*.lock")
        self.write_network_policy("{default: deny, rules: [{allow: 10.1.2.4}], reverse: [9000]}")

        def check_transition(args):
            if args[0] in ("stop", "start", "inspect"):
                with lock.open() as competitor, self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args[0] == "start":
                for service in ("network", "forward"):
                    self.assertFalse((state / "operations" / f"{service}-{name}.lease").exists())
                self.wait_for_publication(port, False)

        self.container.before = check_transition
        self.container.status = 37
        self.assertEqual(self.launch_with_answers(["1\n", "y\n"]), 37)
        self.assertIn("host.sbx:9000", self.errors.getvalue())
        self.assertNotIn(f"127.0.0.1:{port}", self.errors.getvalue())
        self.assert_boots(2)
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        policy = {"default": "deny", "rules": [{"allow": "10.1.2.4"}], "reverse": [9000]}
        run = self.calls("start")[-1][1]
        self.assertEqual(self.calls("network")[1:], [["network", "/fake/container", run, "--policy", policy]])
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 2)
        self.assert_no_leases()

    def test_network_change_restart_bare_applies_new_forward_without_old_reverse_or_host_defaults(self):
        self.write_network_policy("{invalid: true}")
        peer = self.process("-w", self.workspace, "--no-config", "-r", "8080", WAIT="guest")
        self.wait_for(peer, "guest")
        port = self.available_port()
        (self.home / "listening").write_text(str(port))

        def verify_forward(args):
            if args[:2] == ["exec", "-it"]:
                self.wait_for_publication(port, True)

        self.container.before = verify_forward
        self.assertEqual(self.launch_with_answers(["1\n", "Y\n"], "--no-config", "-f", port), 0)
        self.assertEqual(self.calls("network")[1:], [["network", "/fake/container", self.calls("start")[-1][1]]])
        self.assertIn(f"127.0.0.1:{port}", self.errors.getvalue())
        self.assertNotIn("host.sbx:8080", self.errors.getvalue())
        self.assert_no_leases()

    def test_rebuild_during_restart_approval_cannot_stop_the_pinned_workspace(self):
        peer, marker = self.hold_guest()

        def rebuild():
            self.assertEqual(self.cli("build", "ubuntu"), 0)
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "generation|published image"):
            self.launch_with_answers(["1\n", rebuild], "-r", 8080)
        self.assertFalse(self.calls("clean", "retire", "shutdown", "stop", "delete"))
        self.assertEqual(len(self.calls("workspace-provision")), 1)
        marker.unlink()
        self.finish(peer, 0)

    def test_network_change_race_new_run_on_same_disk_invalidates_restart(self):
        self.hold_guest()
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")

        def replace_run():
            record = json.loads(project.read_text())
            del record["checksum"]
            record["run_id"] = change_last_hex_digit(record["run_id"])
            record["checksum"] = sha256(json.dumps({project.stem: record}, sort_keys=True).encode()).hexdigest()
            project.write_text(json.dumps(record))
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["1\n", replace_run], "-r", 8080)
        self.assert_no_network_action()

    def test_network_change_race_replaced_peer_blocks_restart_and_continue_before_exec(self):
        self.hold_guest("remaining")
        peer, marker = self.hold_guest("original")

        def replace_peer():
            nonlocal peer, marker, before
            marker.unlink()
            self.finish(peer, 0)
            with patch("subprocess.Popen", spawn):
                peer, marker = self.hold_guest("replacement")
            before = self.calls("exec")
            return answer

        for answer in ("yes\n", "2\n"):
            before = None
            replies = ["1\n", replace_peer] if answer == "yes\n" else [replace_peer]
            with self.subTest(answer=answer):
                with self.assertRaisesRegex(SystemExit, "changed"):
                    self.launch_with_answers(replies, "-r", 8080)
                self.assertEqual(self.calls("exec"), before)
                self.assertFalse(self.calls("stop", "delete"))
                self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
                self.assert_inventory_row(self.sandbox(), "running", 2)

    def test_network_change_unsafe_incomplete_run_does_not_offer_fallback(self):
        self.hold_guest()
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = project.read_text()
        for field in ("run_id", "network", "source", "effective", "forward", "reverse", "project"):
            record = json.loads(original)
            del record["checksum"]
            if field == "project":
                record["network"]["project"] = {"default": "deny"}
            elif field == "forward":
                del record["network"]["effective"][field]
            elif field == "reverse":
                record["network"]["effective"][field] = [80]
            elif field in ("source", "effective"):
                del record["network"][field]
            else:
                del record[field]
            record["checksum"] = sha256(json.dumps({project.stem: record}, sort_keys=True).encode()).hexdigest()
            project.write_text(json.dumps(record))
            with self.subTest(field=field):
                with self.assertRaisesRegex(SystemExit, "invalid Workspace state" if field == "run_id" else "network"):
                    self.launch_with_answers(["2\n"], "-r", 8080)
                self.assertNotIn("Continue", self.errors.getvalue())
        self.assert_no_network_action()

    def test_network_change_race_source_under_cli_override_invalidates_both_choices(self):
        self.hold_guest()
        config = self.write_network_policy("{reverse: [9000]}")

        def change_source():
            config.write_text("network: {reverse: [9001]}")
            return answer

        for answer in ("2\n", "Y\n"):
            config.write_text("network: {reverse: [9000]}")
            replies = [change_source] if answer == "2\n" else ["1\n", change_source]
            with self.subTest(answer=answer), self.assertRaisesRegex(SystemExit, "changed"):
                self.launch_with_answers(replies, "-r", 8080)
        self.assert_no_network_action()

    def test_network_change_race_rechecks_masked_source_after_proving_exec_delivery(self):
        self.hold_guest()
        config = self.write_network_policy("{reverse: [9000]}")

        def change_during_proof(args):
            if args[0] == "status":
                config.write_text("network: {reverse: [9001]}")

        self.container.before = change_during_proof
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assertIn("9001", config.read_text())
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("start")), 1)

    def test_network_change_race_rechecks_runtime_before_any_exec(self):
        self.hold_guest()
        original = self.disk().read_text()

        def replace_network():
            row = json.loads(original)
            row["configuration"]["networks"] = ["default"]
            self.disk().write_text(json.dumps(row))
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.launch_with_answers(["1\n", replace_network], "-r", 8080)
        with self.assertRaisesRegex(SystemExit, "verify the workspace VM"):
            self.launch_with_answers(["2\n"], "-r", 8080)
        self.assertNotIn("Continue", self.errors.getvalue())
        self.assert_no_network_action()

    def assert_restart_aborts_during_proof(self, change):
        self.hold_guest()
        changed = False

        def change_during_proof(args):
            nonlocal changed
            if args[0] == "status":
                change()
                changed = True

        self.container.before = change_during_proof
        with self.assertRaises(SystemExit):
            self.launch_with_answers(["1\n", "y\n"], "-r", 8080)
        self.assertTrue(changed)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(len(self.calls("start")), 1)

    def test_network_change_race_rechecks_shares_after_proof(self):
        self.assert_restart_aborts_during_proof(lambda: self.share_file(".ssh/known_hosts"))

    def test_network_change_race_rechecks_workspace_after_proof(self):
        def replace():
            self.workspace.rename(self.home / "original")
            self.workspace.mkdir()

        self.assert_restart_aborts_during_proof(replace)

    def test_network_change_race_rechecks_generation_after_proof(self):
        def remove_stage():
            stage = self.calls("workspace-create", "create")[0][1]["generation"]["stage"]
            (self.home / ("tag-" + stage.replace("/", "-"))).unlink()

        self.assert_restart_aborts_during_proof(remove_stage)

    def test_network_change_race_rechecks_host_trust_after_proof(self):
        self.assert_restart_aborts_during_proof(self.enable_roots().unlink)

    def test_network_change_race_rechecks_ownership_after_external_checks(self):
        self.hold_guest()
        name = self.sandbox()
        index = self.home / ".sbx/state/workspaces" / f"{name}.json"

        def break_ownership(args):
            if args == ["host-cas"] and self.calls("status"):
                index.write_text("{}")

        self.container.before = break_ownership
        with self.assertRaisesRegex(SystemExit, "ownership"):
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assertFalse(self.calls("stop", "delete"))

    def test_network_change_race_rechecks_gateway_lease_after_proof(self):
        self.assert_restart_aborts_during_proof(lambda: self.disconnect_gateway(self.calls("start")[0][1]))

    def test_network_change_race_continue_aborts_if_peer_lease_disappears(self):
        peer, _ = self.hold_guest()

        def lose_launcher():
            peer.kill()
            self.finish(peer, -9)
            return "2\n"

        with self.assertRaisesRegex(SystemExit, "uncertain"):
            self.launch_with_answers([lose_launcher], "-r", 8080)
        self.assert_no_network_action()

    def assert_each_uncertain_peer_blocks_stop(self, attempt):
        first, second = [request["process"] for _, request in self.calls("release")]
        self.assertNotEqual(first, second)
        mutations = ("workspace-provision", "workspace-create", "start", "network", "ensure", "prepare", "release",
                     "clean", "retire", "shutdown", "stop", "delete")
        before = self.calls(*mutations)
        for peer in (first, second):
            queried = []

            def uncertain_status(action, reply):
                if action == "status":
                    process = self.calls("status")[-1][1]["process"]
                    queried.append(process)
                    if process == peer:
                        return {"state": "prepared"}
                return reply

            with self.subTest(peer=peer), patch.object(self.container, "mutate", uncertain_status):
                with self.assertRaisesRegex(SystemExit, "uncertain Process"):
                    attempt()
                self.assertIn(peer, queried)
                self.assertIn("Active Processes: 2", self.errors.getvalue())
                self.assertEqual(self.calls(*mutations), before)
                self.assertEqual(self.cli("ls", self.sandbox(), "--format", "json"), 0)
                self.assert_inventory_row(self.sandbox(), "running", 2)

    def test_network_change_restart_requires_every_peer_status(self):
        self.hold_guest("first")
        pending = self.process("-w", self.workspace, WAIT="exec")
        self.wait_for(pending, "exec")

        def restart():
            return self.launch_with_answers(["1\n", "y\n"], "-r", 8080)

        self.assert_each_uncertain_peer_blocks_stop(restart)
        self.assertEqual(restart(), 0)
        self.assert_boots(2)

    def test_monitor_retirement_blocks_restart_until_old_run_is_clear(self):
        self.hold_guest()
        generation = self.calls("start")[0][1]
        with (persistent.state_lock("reap-" + generation), patch.object(ownership, "time", wraps=time) as clock):
            clock.monotonic.side_effect = range(100)
            clock.sleep.return_value = None
            with self.assertRaisesRegex(SystemExit, "monitor.*sbx stop"):
                self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assert_boots(1)
        self.assertEqual(self.cli("stop", self.sandbox()), 0)

    def test_network_change_failure_stopping_does_not_start_or_join(self):
        self.hold_guest()
        self.container.failed_stop_state = "stopped"
        with self.assertRaises(SystemExit) as failure:
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assertEqual(failure.exception.code, 9)
        name = self.sandbox()
        run = self.calls("start")[0][1]
        self.assertEqual(self.calls("start", "stop", "delete"), [["start", run], ["stop", run]])
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-stop", None)

    def test_network_change_failure_gateway_stops_without_fallback_or_guest(self):
        self.hold_guest()
        with patch.dict(os.environ, NETWORK_REPLY="ERROR\n"), self.assertRaisesRegex(SystemExit, "network"):
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assertNotIn("private-marker", self.errors.getvalue())
        self.assert_boots(2)
        self.assertEqual(len(self.calls("network")), 2)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())

    def test_network_change_failure_start_reports_unconfirmed_outcome_without_retrying(self):
        self.hold_guest()
        name = self.sandbox()

        def fail_start(args):
            if args[0] == "start":
                raise SystemExit(9)

        self.container.before = fail_start
        with self.assertRaises(SystemExit) as failure:
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        self.assertEqual(failure.exception.code, 9)
        self.assertIn("sbx ls", self.errors.getvalue())
        self.assert_boots(2, retired=1)
        self.assertEqual(len(self.calls("network")), 1)
        self.assertEqual(len([call for call in self.calls("exec") if call[1] == "-it"]), 1)
        self.assertFalse(self.root().exists())
        self.assertNotEqual(name, self.sandbox(-1))
        name = self.sandbox(-1)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-start", None)

    def assert_restart_aborts_after_stop(self, change, message):
        self.hold_guest()

        def change_during_stop(args):
            if args[0] == "stop":
                change()

        self.container.before = change_during_stop
        with self.assertRaises(SystemExit) as failure:
            self.launch_with_answers(["1\n", "yes\n"], "-r", 8080)
        diagnostic = self.errors.getvalue() if failure.exception.code == 2 else str(failure.exception)
        self.assertIn(message, diagnostic)
        self.assert_boots(1)
        self.assert_no_leases()

    def test_network_change_race_during_stop_does_not_start_with_stale_consent(self):
        self.assert_restart_aborts_after_stop(lambda: self.write_network_policy("{default: deny}"), "settings changed")
        self.assertFalse(self.root(-1).exists())

    def test_network_change_race_trust_loss_during_stop_leaves_no_workspace(self):
        self.assert_restart_aborts_after_stop(self.enable_roots().unlink, "stale trust")

    def test_network_change_race_workspace_loss_during_stop_leaves_no_workspace(self):
        def replace():
            self.workspace.rename(self.home / "original")
            self.workspace.mkdir()

        self.assert_restart_aborts_after_stop(replace, "workspace")

    def test_network_snapshot_is_required_only_while_running(self):
        first = self.process("-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        record = json.loads(project.read_text())
        del record["checksum"]
        del record["network"]
        record["checksum"] = sha256(json.dumps({project.stem: record}, sort_keys=True).encode()).hexdigest()
        project.write_text(json.dumps(record))
        with self.assertRaisesRegex(SystemExit, "network"):
            self.cli("-w", self.workspace)
        self.assert_single_guest()
        marker.unlink()
        self.finish(first, 0)
        self.assertEqual(self.cli("-r", 8192, "-w", self.workspace), 0)
        self.assert_boots(2)
        self.assertEqual(self.calls("network")[-1][-1]["reverse"], [8192])

    def test_network_snapshot_inherits_running_ports_but_recomputes_for_a_new_start(self):
        config = self.write_network_policy("{reverse: [8000]}")
        first = self.process("-r", "8080", "-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        try:
            self.assertEqual(self.cli("-w", self.workspace), 0)
            self.assertEqual(self.cli("-w", self.workspace, "-r", 8080), 0)
            before = self.calls("exec", "network", "start", "stop")
            for args in (("-r", 8000), ("-r", 8080, "-r", 8888), ("-f", 8888)):
                with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "network"):
                    self.cli("-w", self.workspace, *args)
            for new_config in ("{reverse: [8001]}", "{reverse: [8000], forward: [8081]}", "{}"):
                config.write_text("network: " + new_config)
                with self.subTest(new_config=new_config), self.assertRaisesRegex(SystemExit, "network"):
                    self.cli("-w", self.workspace, "--reverse", 8080)
            self.assertEqual(self.calls("exec", "network", "start", "stop"), before)
        finally:
            marker.unlink()
            self.finish(first, 0)
        config.unlink()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("network")[-1], ["network", "/fake/container", self.calls("start")[-1][1]])
        self.assertEqual(len(self.calls("workspace-provision")), 2)

    def test_gateway_policy_sends_only_the_captured_ordered_rules(self):
        config = self.write_network_policy("""
          default: deny
          rules:
            - allow: '192.168.127.1'
            - deny: '10.1.2.3'
            - allow: '192.168.126.2'
            - allow: '240.0.0.1'
        """)

        def replace_config(args):
            if args[0] == "system":
                config.write_text("network: {default: allow}")

        original = config.read_text()
        self.container.before = replace_config
        with self.assertRaisesRegex(SystemExit, "settings changed"):
            self.cli("-w", self.workspace)
        self.assertFalse(self.calls("workspace-create", "create", "start", "network", "exec"))
        self.container.before = lambda args: None
        config.write_text(original)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        name = self.calls("start")[0][1]
        expected = {"default": "deny", "rules": [
            {"allow": "192.168.127.1"}, {"deny": "10.1.2.3"}, {"allow": "192.168.126.2"}, {"allow": "240.0.0.1"},
        ]}
        self.assertEqual(self.calls("network"), [["network", "/fake/container", name, "--policy", expected]])
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        self.assertEqual(self.calls("network")[1], ["network", "/fake/container", self.calls("start")[1][1]])

    def test_gateway_policy_defaults_are_explicit_on_the_wire(self):
        for policy, default, rules in (
            ("{}", "allow", []), ("{default: deny}", "deny", []),
            ("{rules: [{deny: 198.51.100.2}]}", "allow", [{"deny": "198.51.100.2"}]),
        ):
            with self.subTest(policy=policy):
                self.write_network_policy(policy)
                self.assertEqual(self.cli("-w", self.workspace), 0)
                self.assertEqual(self.calls("network")[-1][3:], ["--policy", {"default": default, "rules": rules}])

    def test_gateway_policy_persistent_validation_and_no_config_isolation(self):
        self.write_network_policy("{rules: [{allow: 10.1.2.3, methods: [GET]}]}")
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertIn("network", self.errors.getvalue())
        self.run_container.assert_not_called()

        self.write_network_policy("{default: deny}")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.cli("--no-config", "-w", self.workspace), 0)
        configured, bare = [call[1] for call in self.calls("start")]
        self.assertNotEqual(configured, bare)
        self.assertEqual(self.calls("network"), [
            ["network", "/fake/container", configured, "--policy", {"default": "deny", "rules": []}],
            ["network", "/fake/container", bare],
        ])

    def test_gateway_policy_drift_blocks_only_new_joins_until_stop(self):
        config = self.write_network_policy("{rules: [{deny: 10.1.2.3}]}")
        first = self.process("-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        name = self.sandbox()
        try:
            config.write_text("network: {rules: [{deny: '10.1.2.3'}], default: allow}")
            self.assertEqual(self.cli("-w", self.workspace), 0)
            before = self.calls("workspace-create", "create", "start", "network", "exec", "stop", "delete")
            for replacement in (
                "network: {rules: [{deny: 10.1.2.4}]}", "network: {rules: [{deny: 10.1.2.3}], default: deny}", "",
            ):
                config.write_text(replacement)
                with self.subTest(replacement=replacement), self.assertRaisesRegex(SystemExit, "network"):
                    self.cli("-w", self.workspace)
            self.assertEqual(self.calls("workspace-create", "create", "start", "network", "exec", "stop", "delete"), before)
            self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
            self.assert_inventory_row(name, "running", 1)
        finally:
            marker.unlink()
            self.finish(first, 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("network")[-1], ["network", "/fake/container", self.calls("start")[-1][1]])
        self.write_network_policy("{default: deny}")
        self.assertEqual(self.cli("-w", self.workspace), 0)
        run = self.calls("start")[-1][1]
        expected = ["network", "/fake/container", run, "--policy", {"default": "deny", "rules": []}]
        self.assertEqual(self.calls("network")[-1], expected)
        self.assertEqual(len(self.calls("workspace-provision")), 3)
        config.unlink()
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", name)
        self.assertFalse(self.root().exists())
        self.assert_retired(3)

    def test_gateway_policy_failure_never_retries_unfiltered_or_prints_helper_errors(self):
        self.write_network_policy("{default: deny}")
        child = self.process("-w", self.workspace, NETWORK_REPLY="ERROR\n", EXIT_NETWORK="1")
        _, errors = child.communicate(timeout=5)
        self.assertNotEqual(child.returncode, 0)
        self.assertIn("network", errors)
        self.assertNotIn("private-marker", errors)
        self.assertEqual(self.calls("exec"), [])
        expected = ["--policy", {"default": "deny", "rules": []}]
        self.assertEqual([call[3:] for call in self.calls("network")], [expected])
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertEqual(len(self.calls("delete")), 1)

    def test_gateway_policy_cannot_be_added_by_joining_an_unfiltered_peer(self):
        first = self.process("-w", self.workspace, WAIT="exec")
        marker = self.wait_for(first, "exec")
        try:
            self.write_network_policy("{default: deny}")
            with self.assertRaisesRegex(SystemExit, "network"):
                self.cli("-w", self.workspace)
            self.assert_single_guest()
            self.assertEqual(self.calls("stop"), [])
        finally:
            marker.unlink()
            self.finish(first, 0)

    def test_gateway_policy_change_cannot_restart_under_a_live_gateway_lease(self):
        self.leave_detached_workspace()
        name = self.calls("start")[0][1]
        self.write_network_policy("{default: deny}")
        for service in ("network", "forward"):
            lease = self.home / ".sbx/state" / "operations" / f"{service}-{name}.lease"
            with self.subTest(service=service), lease.open("x") as worker:
                lease.chmod(0o600)
                fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(SystemExit, "network"):
                    self.cli("-w", self.workspace)
                with self.assertRaisesRegex(SystemExit, "network"):
                    self.cli("stop", self.sandbox(), "--force")
                self.assertEqual(self.calls("start"), [["start", name]])
            lease.unlink()
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)

    def test_one_ready_gateway_survives_first_terminal_until_last_stop(self):
        first = self.process("-w", self.workspace, WAIT="exec", NAME="first")
        a = self.wait_for(first, "first")
        name = self.calls("start")[0][1]
        gateway = ["network", "/fake/container", name]
        self.assertEqual(self.calls("network", "exec")[0], gateway)
        second = self.process("-w", self.workspace, WAIT="exec", NAME="second")
        b = self.wait_for(second, "second")
        a.unlink()
        self.finish(first, 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assertEqual(self.calls("network", "stop"), [gateway])
        b.unlink()
        self.finish(second, 0)
        self.assertEqual(self.cli("-w", self.workspace), 0)
        next_run = self.calls("start")[1][1]
        self.assertNotEqual(next_run, name)
        self.assertEqual(self.calls("network", "stop"), [gateway, ["stop", name],
                                                        ["network", "/fake/container", next_run], ["stop", next_run]])

    def disconnect_gateway(self, name):
        gateway = self.home / ("network-" + name)
        pid = int(gateway.read_text())
        gateway.unlink()
        self.wait_for_exit(pid)

    def wait_for_exit(self, pid):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.01)
        self.fail(f"process {pid} did not exit")

    def test_missing_gateway_blocks_join_without_changing_running_peer(self):
        first = self.process("-w", self.workspace, WAIT="exec", NAME="first")
        marker = self.wait_for(first, "first")
        name = self.calls("start")[0][1]

        def during_verification(args):
            if args[0] == "workspace-verify" and "workload" in args[1]:
                self.container.before = lambda args: None
                self.disconnect_gateway(name)

        self.container.before = during_verification
        before = self.calls("start", "network", "exec", "stop", "delete")
        for phase in ("during verification", "already missing"):
            with self.subTest(phase=phase), self.assertRaisesRegex(SystemExit, "network"):
                self.cli("-w", self.workspace)
            self.assertEqual(self.calls("start", "network", "exec", "stop", "delete"), before)
        marker.unlink()
        self.finish(first, 0)
        self.assertEqual(self.calls("stop"), [["stop", self.calls("start")[0][1]]])

    def test_failed_reaper_shutdown_after_final_retirement_is_visible_and_recoverable(self):
        child, release = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]
        (self.home / process).write_text("0")
        self.container.failed_stop_state = "stopped"
        with self.assertRaises(SystemExit):
            self.reconcile(scope)
        release.unlink()
        _, errors = child.communicate(timeout=5)
        self.assertNotEqual(child.returncode, 0)
        self.assertIn("cleanup", errors)
        self.assertEqual(self.cli("ls", scope.vm_id, "--format", "json"), 0)
        self.assert_inventory_row(scope.vm_id, "unresolved-stop", None)
        self.assertTrue(self.root().exists())
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop(scope.vm_id, "n\n")
        warning = self.errors.getvalue()
        for detail in (self.workspace.name, scope.vm_id, "Environments: 0", "discard"):
            self.assertIn(detail, warning)
        self.disconnect_gateway(scope.generation)
        self.assertEqual(self.force_stop(scope.vm_id, "y\n"), 0)
        self.assertFalse(self.root().exists())
        self.assert_retired(1)

    def test_monitor_retirement_last_launcher_preserves_guest_failure(self):
        self.container.status = 37

        def leave_monitor(args):
            if args[0] == "stop":
                self.enterContext(persistent.state_lock("watch-" + args[1]))

        self.container.before = leave_monitor
        with patch.object(ownership, "time", wraps=time) as clock:
            clock.monotonic.side_effect = range(100)
            clock.sleep.return_value = None
            self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 37)
        self.assertIn("monitor", self.errors.getvalue())
        self.assertNotIn("Stopped", self.errors.getvalue())
        self.assert_retired(1)

    def test_monitor_retirement_last_launcher_checks_reaper_receipt(self):
        child, release = self.hold_guest()
        scope = ownership.Scope(self.sandbox(), self.calls("start")[0][1])
        process = self.calls("release")[0][1]["process"]
        (self.home / process).write_text("37")
        with persistent.state_lock("reap-" + scope.generation):
            self.assertFalse(self.reconcile(scope))
            release.unlink()
            _, errors = child.communicate(timeout=9)
        self.assertEqual(child.returncode, 37, errors)
        self.assertIn("monitor", errors)
        self.assertEqual(self.cli("stop", scope.vm_id), 0)

    def test_terminal_cleanup_warning_preserves_guest_failure(self):
        self.container.status = 37
        self.container.failed_stop_state = "running"
        with patch.dict(os.environ, NO_COLOR="1"):
            self.assertEqual(self.cli("-w", self.workspace, is_terminal=True), 37)
        name = self.sandbox()
        self.assertEqual(self.errors.getvalue().splitlines().count(f"WARNING: cleanup failed for {name}: 9"), 1)
        self.assertEqual(self.calls("stop"), [["stop", self.calls("start")[0][1]]])

    def test_stop_failure_reports_cleanup_and_preserves_guest_failure(self):
        for code, state in ((37, "running"), (0, "running"), (37, "stopped"), (0, "stopped")):
            directory = self.home / f"{code}-{state}"
            directory.mkdir()
            self.container.status = code
            self.container.failed_stop_state = state
            with self.subTest(code=code, state=state):
                result = self.cli("ubuntu", "-w", directory)
                self.assertEqual(result, code or 9)
                self.assertIn("cleanup", self.errors.getvalue())
                name = self.sandbox(-1)
                self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
                self.assert_inventory_row(name, "unresolved-stop", None, workspace=directory)
                with self.assertRaisesRegex(SystemExit, "stop"):
                    self.cli("ubuntu", "-w", directory)
        self.assertEqual(len(self.calls("stop")), 4)

    def create_idle_vm(self, *args):
        previous = self.calls("clean") if (self.home / "calls").exists() else []

        def interrupt(event):
            if event[0] == "inventory" and self.calls("clean") != previous:
                raise KeyboardInterrupt

        with patch.object(self.container, "before", interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli(*args, "-w", self.workspace)
        key, _ = persistent.project_identity(self.workspace)
        with persistent.state_lock(key) as state:
            record = persistent.read_project(state, key)
            self.assertEqual(record["processes"], {})
            self.disconnect_gateway(record["run_id"])
            persistent.release_gateway(state, record["run_id"])
            return record["instance"]["id"]

    def lose_owner(self, workspace):
        child = self.process("-w", workspace, WAIT="guest", NAME="lost-owner")
        self.wait_for(child, "lost-owner")
        child.kill()
        self.finish(child, -9)

    def hold_guest(self, marker="guest", **env):
        child = self.process("-w", self.workspace, WAIT="guest", NAME=marker, **env)
        return child, self.wait_for(child, marker)

    def test_stop_workspace_by_directory_or_current_identity(self):
        for args in ((), ("-w", self.workspace), ("--workspace", self.workspace)):
            self.create_idle_vm()
            with chdir(self.workspace):
                self.assertEqual(self.cli("stop", *args), 0)
            self.assertFalse(self.root(-1).exists())
        self.create_idle_vm()
        self.workspace.rename(self.home / "replaced")
        self.workspace.mkdir()
        with self.assertRaisesRegex(SystemExit, "changed"):
            self.cli("stop", "-w", self.workspace)
        self.assertTrue(self.root(-1).exists())
        self.assertEqual(self.cli("stop", self.sandbox(-1)), 0)

    def test_rm_is_an_image_name_not_a_management_command(self):
        with chdir(self.workspace):
            with self.assertRaises(SystemExit) as error:
                self.cli("rm")
            self.assertEqual(error.exception.code, 2)
            self.assertIn("sbx build rm", self.errors.getvalue())
            self.run_container.assert_not_called()
            recipe = self.home / ".sbx/images/rm/Containerfile"
            recipe.parent.mkdir(parents=True, mode=0o700)
            recipe.write_text('FROM ubuntu:24.04\nUSER sandbox\nCMD ["/bin/bash"]\n')
            self.assertEqual(self.cli("build", "rm", "--no-config"), 0)
            self.assertEqual(self.cli("rm", "--no-config"), 0)
            self.assertEqual(self.container.guest_commands, [(self.calls("start")[0][1], ["/bin/bash"])])
        self.assert_boots(1)

    def test_stop_all_requires_one_selector_and_accepts_empty_inventory(self):
        for args in (("-w", ".", "-a"), ("-w", ".", "012345abcdef"), ("-a", "012345abcdef"),
                     ("012345abcdef", "--all", "--force")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.cli("stop", *args)
            self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()
        (self.home / "calls").touch()
        for args in (("-a",), ("--all",), ("-af",), ("-fa",), ("--all", "--force")):
            with self.subTest(args=args):
                self.assertEqual(self.cli("stop", *args), 0)
                self.assertRegex(self.output.getvalue() + self.errors.getvalue(), r"(?i)all workspaces.*stopped")
        self.assertFalse(self.calls("stop", "delete"))

    def test_stop_all_retires_each_idle_run_and_reclaims_private_disks(self):
        first = self.create_idle_vm()
        other = self.home / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other):
            second = self.create_idle_vm()
        disks = [self.root(), self.root(1)]
        for name, disk in zip((first, second), disks, strict=True):
            disk.write_bytes(f"guest data for {name}".encode())
        runs = [call[1] for call in self.calls("start")]
        self.assertEqual(self.cli("stop", "-a"), 0)
        for verb in ("stop", "delete"):
            self.assertCountEqual(self.calls(verb), [[verb, run] for run in runs])
        for disk in disks:
            self.assertFalse(disk.exists())
        self.assertFalse(list(self.home.glob(".sbx/state/workspaces/project-*.json")))
        self.assertEqual(self.cli("stop", "-af"), 0)

    def test_stop_all_preflights_busy_peers_before_stopping_idle_runs(self):
        self.create_idle_vm()
        busy = self.home / "busy-workspace"
        busy.mkdir()
        child = self.process("-w", busy, WAIT="guest", NAME="busy")
        self.wait_for(child, "busy")
        key, _ = persistent.project_identity(busy)
        with persistent.state_lock(key) as state:
            name = persistent.read_project(state, key)["instance"]["id"]
        for live in (True, False):
            if not live:
                child.kill()
                self.finish(child, -9)
            with self.assertRaises(SystemExit) as error:
                self.cli("stop", "--all")
            details = self.errors.getvalue() + str(error.exception)
            self.assertRegex(details, r"(?i)1 (?:recorded |active )?Process(?:es)?\b|Processes: 1\b")
            for text in (name, busy.name, "sbx ps", "sbx stop -af"):
                self.assertIn(text, details)
            self.assertFalse(self.calls("stop", "delete"))

    def test_stop_all_does_not_consume_pending_release(self):
        def interrupt(command, packet, permit):
            result = self.container.exchange(command, packet, permit)
            if command[1] == "workspace-release":
                raise KeyboardInterrupt
            return result

        with patch("sbx.runtime.workspace._exchange", interrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("-w", self.workspace)
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        before = project.read_bytes()
        reply = self.home / (json.loads(before)["intent"]["id"] + ".reply")
        contents = reply.read_bytes()
        with patch.object(persistent, "get_version", return_value="10.20.31"), self.assertRaises(SystemExit):
            self.launch_with_answers(["y\n"])
        self.assertEqual(project.read_bytes(), before)
        self.assertEqual(reply.read_bytes(), contents)
        with self.assertRaises(SystemExit) as error:
            self.force_stop("--all", "\n")
        self.assertEqual(project.read_bytes(), before)
        self.assertEqual(reply.read_bytes(), contents)
        self.assertIn(f"sbx stop -f {self.sandbox()}", self.errors.getvalue() + str(error.exception))
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop(self.sandbox(), "\n")
        self.assertEqual(project.read_bytes(), before)
        self.assertEqual(reply.read_bytes(), contents)
        self.assertEqual(self.force_stop(self.sandbox(), "y\n"), 0)
        self.assert_retired(1)

    def test_stop_all_force_confirms_once_for_running_and_stale_runs(self):
        self.lose_owner(self.workspace)
        stale = self.sandbox()
        self.disconnect_gateway(self.calls("start")[0][1])
        row = json.loads(self.disk().read_text())
        row["status"]["state"] = "stopped"
        self.disk().write_text(json.dumps(row))
        other = self.home / "live-workspace"
        other.mkdir()
        child = self.process("-w", other, WAIT="guest", NAME="live")
        self.wait_for(child, "live")
        projects = {path: path.read_bytes() for path in self.home.glob(".sbx/state/workspaces/project-*.json")}
        for stream in ("input_tty", "error_tty"):
            with self.assertRaisesRegex(SystemExit, "terminal"):
                self.force_stop("--all", "y\n", **{stream: False})
        for answer in ("", "\n", "yes"):
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.force_stop("-a", answer)
        self.assertEqual({path: path.read_bytes() for path in projects}, projects)
        self.assertFalse(self.calls("clean", "stop", "delete"))

        def approve():
            preview = Text.from_ansi(self.errors.getvalue()).plain
            self.assertNotRegex(preview, r"\bVMs?\b")
            for value in ("ID", "VERSION", "STATE", "ENVIRONMENTS", "PROCESSES", "WORKSPACE", stale, other.name,
                          "stale", "running", "unsaved", "discard", "mounted host", "unseen", "[y/N]"):
                self.assertIn(value, preview)
            for data in projects.values():
                record = json.loads(data)
                self.assertIn(record["instance"]["id"], preview)
                self.assertIn(record["runtime_version"], preview)
            for path in self.home.glob(".sbx/state/locks/*.lock"):
                if path.name.startswith(("project-", "disk-", "startup.")):
                    with path.open() as competitor:
                        fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return "yes\n"

        answer = Mock(side_effect=approve)
        self.assertEqual(self.force_stop("-a", answer), 0)
        answer.assert_called_once()
        result = Text.from_ansi(self.errors.getvalue()).plain.split("[y/N]")[-1]
        self.assertRegex(result, rf"(?i)(cleared|recovered).*{stale}")
        self.assertNotIn(f"Stopped {stale}", result)
        self.assertEqual(self.calls("stop"), [["stop", self.calls("start")[1][1]]])
        self.assertEqual(len(self.calls("delete")), 2)
        for path in projects:
            self.assertFalse(path.exists())

    def test_stop_all_preflight_never_reclaims_a_detached_workspace_before_consent(self):
        name = self.leave_detached_workspace()
        other = self.home / "active"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.hold_guest()
        with self.assertRaisesRegex(SystemExit, "cancelled"):
            self.force_stop("-a", "n\n")
        self.assertIn(name, self.errors.getvalue())
        self.assertTrue(self.root().exists())
        self.assertEqual(self.force_stop("-a", "y\n"), 0)
        self.assertFalse(self.root().exists())
        self.assert_boots(2)

    def test_stop_all_rejects_new_target_before_first_mutation(self):
        self.create_idle_vm()
        other = self.home / "arriving-workspace"
        other.mkdir()

        def add_target():
            with patch.object(self, "workspace", other):
                self.create_idle_vm()
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "changed"):
            self.force_stop("--all", add_target)
        self.assertFalse(self.calls("stop", "delete"))

    def test_stop_all_preflights_guest_before_prompt_and_rechecks_after_consent(self):
        self.hold_guest()
        answer = Mock(return_value="y\n")

        def uncertain(action, reply):
            return {"state": "prepared"} if action == "status" else reply

        with patch.object(self.container, "mutate", uncertain), self.assertRaises(SystemExit):
            self.force_stop("--all", answer)
        answer.assert_not_called()
        self.assertFalse(self.calls("clean", "stop", "delete"))

        def change_status(action, reply):
            if action == "status" and answer.called:
                return {"state": "exited", "exit": 0}
            return reply

        with patch.object(self.container, "mutate", change_status), self.assertRaisesRegex(SystemExit, "changed"):
            self.force_stop("--all", answer)
        answer.assert_called_once()
        self.assertFalse(self.calls("clean", "stop", "delete"))

    def test_stop_all_reports_failure_and_finishes_independent_target(self):
        self.create_idle_vm()
        other = self.home / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm()

        def workspace_runs():
            records = [json.loads(path.read_text()) for path in self.home.glob(".sbx/state/workspaces/project-*.json")]
            return [(record["instance"]["id"], record["run_id"]) for record in records]

        names = {run: name for name, run in workspace_runs()}
        attempted = []

        def fail_first_stop(args):
            if args[0] == "stop":
                attempted.append(args[1])
                self.container.failed_stop_state = "running" if len(attempted) == 1 else None

        with patch.object(self.container, "before", fail_first_stop):
            self.assertNotEqual(self.cli("stop", "-a"), 0)
        self.assertCountEqual(attempted, names.keys())
        failed, stopped = (names[run] for run in attempted)
        self.assertEqual(self.calls("delete"), [["delete", attempted[1]]])
        messages = self.errors.getvalue()
        self.assertRegex(messages, rf"{failed}.*stop failed")
        self.assertNotIn(f"Stopped {failed}", messages)
        self.assertIn(f"Stopped {stopped}", messages)
        self.assertNotRegex(messages, rf"{stopped}.*stop failed")
        self.assertCountEqual(workspace_runs(), [(failed, attempted[0])])

    def test_stop_all_stops_when_new_run_arrives_during_execution(self):
        self.create_idle_vm()
        second = self.home / "second-workspace"
        second.mkdir()
        with patch.object(self, "workspace", second):
            self.create_idle_vm()
        other = self.home / "arriving-workspace"
        other.mkdir()
        arrivals = []

        def arrive(args):
            if args[0] == "stop" and not arrivals:
                with patch.object(self, "workspace", other):
                    arrivals.append(self.create_idle_vm())

        with patch.object(self.container, "before", arrive):
            self.assertNotEqual(self.cli("stop", "--all"), 0)
        self.assertEqual(len(arrivals), 1)
        self.assertEqual(len(self.calls("stop")), 1)
        self.assertEqual(len(self.calls("delete")), 1)

    def test_stop_all_shows_unknown_version_and_rejects_lease_loss_during_consent(self):
        child, _ = self.hold_guest()
        project, = self.home.glob(".sbx/state/workspaces/project-*.json")
        with persistent.state_lock(project.stem) as state:
            record = persistent.read_project(state, project.stem)
            del record["runtime_version"]
            persistent.save_project(state, project.stem, record)

        def lose_lease():
            self.assertRegex(Text.from_ansi(self.errors.getvalue()).plain, r"VERSION\s+\?")
            child.kill()
            self.finish(child, -9)
            return "y\n"

        with patch.dict(os.environ, COLUMNS="80"), self.assertRaisesRegex(SystemExit, "changed"):
            self.force_stop("-a", lose_lease)
        self.assertFalse(self.calls("clean", "stop", "delete"))
        self.assertEqual(self.force_stop("--all", "y\n"), 0)
        self.assert_retired(1)

    def test_stop_all_blocks_unverified_reservation_without_inventing_owner(self):
        self.create_idle_vm()
        other = self.home / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other):
            orphan = self.create_idle_vm()
        key, _ = persistent.project_identity(other)
        (self.home / ".sbx/state/workspaces" / f"{key}.json").unlink()
        self.assertEqual(self.cli("ls", "--format", "json"), 1)
        self.assertIn(orphan, self.errors.getvalue())
        self.assertIn("ownership", self.errors.getvalue())
        self.assertEqual([row["id"] for row in json.loads(self.output.getvalue())], [self.sandbox()])
        with self.assertRaises(SystemExit) as error:
            self.cli("stop", "-a")
        self.assertIn(orphan, self.errors.getvalue() + str(error.exception))
        self.assertFalse(self.calls("stop", "delete"))

    def test_stop_all_rechecks_other_launcher_before_mutating_first_guest(self):
        other = self.home / "other-workspace"
        other.mkdir()
        owners = {}
        for path in (self.workspace, other):
            child = self.process("-w", path, WAIT="guest", NAME="held-" + path.name)
            self.wait_for(child, "held-" + path.name)
            owners[self.calls("release")[-1][1]["process"]] = child
        observed = set()

        def lose_other_owner(event):
            if event[0] != "status":
                return
            process = event[1]["process"]
            if observed and process not in observed:
                self.container.before = lambda args: None
                peer = next(child for nonce, child in owners.items() if nonce != process)
                peer.kill()
                self.finish(peer, -9)
            observed.add(process)

        def approve():
            self.container.before = lose_other_owner
            return "y\n"

        with patch.object(self.container, "before", lambda args: None):
            self.assertNotEqual(self.force_stop("--all", approve), 0)
        self.assertFalse(self.calls("clean", "stop", "delete"))

    def release_after_contention(self, clock, competitor):
        elapsed = 0

        def advance(delay):
            nonlocal elapsed
            with persistent.state_lock("startup", wait=False), persistent.state_lock("admission", wait=False):
                elapsed += delay
                self.assertLess(elapsed, 30)
                if elapsed >= 1:
                    competitor.close()

        clock.monotonic.side_effect = lambda: elapsed
        clock.sleep.side_effect = advance

    def test_stop_all_tolerates_brief_workspace_contention_but_refuses_a_held_lock(self):
        name = self.create_idle_vm()
        key, _ = persistent.project_identity(self.workspace)
        competitor = self.enterContext(ExitStack())
        competitor.enter_context(persistent.state_lock(key))
        with patch.object(persistent, "time", wraps=time) as clock:
            clock.monotonic.side_effect = range(100)
            clock.sleep.return_value = None
            with self.assertRaises(SystemExit) as error:
                self.cli("stop", "--all")
        self.assertIn(name, self.errors.getvalue() + str(error.exception))
        self.assertFalse(self.calls("stop", "delete"))

        with patch.object(persistent, "time", wraps=time) as clock:
            self.release_after_contention(clock, competitor)
            self.assertEqual(self.cli("stop", "-a"), 0)
        self.assert_retired(1)

    def test_stop_all_can_limit_preflight_and_execution_to_selected_runs(self):
        name = self.create_idle_vm()
        run = self.calls("start")[0][1]
        other = self.home / "other-workspace"
        other.mkdir()
        child = self.process("-w", other, WAIT="guest", NAME="other")
        self.wait_for(child, "other")

        def selected(record):
            return record["instance"]["id"] == name

        with redirect_stderr(io.StringIO()) as messages:
            self.assertEqual(persistent.stop_all(Path("/fake/container"), force=False, select=selected), 0)
            self.assertEqual(persistent.stop_all(Path("/fake/container"), force=False, select=selected), 0)
        self.assertNotIn("All workspaces are stopped", messages.getvalue())
        self.assertEqual(self.calls("stop", "delete"), [["stop", run], ["delete", run]])
        self.assertIsNone(child.poll())

    def test_stop_all_checks_stopped_monitor_before_touching_running_peer(self):
        self.leave_detached_workspace()
        generation = self.calls("start")[0][1]
        endpoint = self.state / "operations" / f"{generation}.sock"
        other = self.home / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm()
        endpoint.touch()
        before = self.calls("stop", "delete")
        with patch.object(ownership, "time", wraps=time) as clock:
            clock.monotonic.side_effect = range(100)
            clock.sleep.return_value = None
            with self.assertRaises(SystemExit):
                self.cli("stop", "--all")
        self.assertIn("monitor", self.errors.getvalue())
        self.assertEqual(self.calls("stop", "delete"), before)
        self.assertTrue(endpoint.exists())

    def test_stop_active_suggests_force_for_live_or_lost_launchers(self):
        first, _ = self.hold_guest()
        name = self.sandbox()
        with self.assertRaisesRegex(SystemExit, f"sbx stop {name} --force") as error:
            self.cli("stop", name)
        self.assertIn(f"sbx ps {name}", str(error.exception))
        first.kill()
        self.finish(first, -9)
        with self.assertRaisesRegex(SystemExit, "uncertain") as error:
            self.cli("stop", name)
        self.assertIn(f"sbx stop --force {name}", str(error.exception))
        self.assertIn(f"sbx ps {name}", str(error.exception))
        self.assertFalse(self.calls("stop", "delete"))

    def test_monitor_retirement_releases_workspace_locks_and_checks_only_stopped_run(self):
        name = self.create_idle_vm()
        generation = self.calls("start")[0][1]
        directory = self.state
        monitors = self.enterContext(ExitStack())
        monitors.enter_context(persistent.state_lock("watch-" + generation))
        self.enterContext(persistent.state_lock("watch-" + change_last_hex_digit(generation)))
        project, = directory.glob("locks/project-*.lock")
        runtime = self.root().stat()
        disk = directory / "locks" / f"disk-{runtime.st_dev}-{runtime.st_ino}.lock"
        endpoint = directory / "operations" / f"{generation}.sock"
        elapsed = 0

        def retire(delay):
            nonlocal elapsed
            for path in (project, disk):
                with path.open() as competitor:
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertNotIn("Stopped", self.errors.getvalue())
            previous = elapsed
            elapsed += delay
            self.assertLessEqual(elapsed, 5.1)
            if previous < 1 <= elapsed:
                monitors.close()
                monitors.enter_context(persistent.state_lock("reap-" + generation))
            elif previous < 2 <= elapsed:
                endpoint.touch()
                monitors.close()
            elif previous < 4.9 <= elapsed:
                endpoint.unlink()

        with patch.object(ownership, "time", wraps=time) as clock:
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = retire
            self.assertEqual(self.cli("stop", name, is_terminal=True), 0)
        self.assertGreaterEqual(elapsed, 4.9)
        self.assertIn("Stopped", self.errors.getvalue())
        for role in ("watch", "reap"):
            self.assertTrue((directory / "locks" / f"{role}-{generation}.lock").is_file())

    def test_monitor_retirement_timeout_and_retry(self):
        name = self.create_idle_vm()
        generation = self.calls("start")[0][1]
        project, = self.state.glob("workspaces/project-*.json")
        endpoint = self.state / "operations" / f"{generation}.sock"
        endpoint.touch()
        elapsed = 0

        def advance(delay):
            nonlocal elapsed
            elapsed += delay
            self.assertLessEqual(elapsed, 5.1)

        with patch.object(ownership, "time", wraps=time) as clock:
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = advance
            for attempt in (lambda: self.force_stop(name, "y\n"), lambda: self.cli("stop", name),
                            lambda: self.cli("stop", "-f", name)):
                elapsed = 0
                with self.assertRaisesRegex(SystemExit, "monitor.*sbx stop"):
                    attempt()
                self.assertGreaterEqual(elapsed, 5)
                self.assertNotIn("Stopped", self.errors.getvalue())
                record = json.loads(project.read_text())
                self.assertIsNone(record["run_id"])
                self.assertEqual(record["last_run"], generation)
                self.assertTrue(self.root().exists())
                self.assertTrue(endpoint.exists())
        endpoint.unlink()
        self.assertEqual(self.cli("stop", name), 0)
        self.assert_retired(1)

    def test_monitor_retirement_live_runner_waits_for_automatic_cleanup(self):
        from integration_network import NetworkIntegrationTests

        self.assertEqual(self.cli("-w", self.workspace), 0)
        runner = NetworkIntegrationTests()
        runner.workspace = self.workspace
        runner.disk = self.sandbox()
        runner.state = self.state
        generation = self.calls("start")[0][1]
        endpoint = self.state / "operations" / f"{generation}.sock"
        endpoint.touch()
        with patch("integration_network.time", wraps=time) as clock:
            clock.sleep.side_effect = lambda delay: endpoint.unlink()
            self.assertTrue(runner.wait_for_owner_cleanup(generation))
        self.assertFalse(endpoint.exists())

    def test_monitor_retirement_refuses_replacement_of_the_locked_state_directory(self):
        name = self.leave_detached_workspace()
        directory = self.home / ".sbx/state"
        saved = self.home / "moved-state"
        check = ownership.check_retired

        def substitute(state, scope, *, wait=False):
            check(state, scope, wait=wait)
            if wait:
                directory.rename(saved)
                directory.mkdir(mode=0o700)
                for entry in saved.iterdir():
                    entry.rename(directory / entry.name)

        with patch.object(ownership, "check_retired", substitute), self.assertRaisesRegex(SystemExit, "state"):
            self.cli("stop", name)
        self.assertTrue(self.root().exists())
        self.assertTrue(list(directory.glob("workspaces/project-*.json")))

    def test_monitor_retirement_inventory_and_removal(self):
        name = self.leave_detached_workspace()
        generation = self.calls("start")[0][1]
        project, = self.state.glob("workspaces/project-*.json")
        before = project.read_bytes()
        with persistent.state_lock("reap-" + generation):
            self.assertEqual(self.cli("ls", "--format", "json"), 1)
            row, = json.loads(self.output.getvalue())
            self.assertEqual((row["state"], row["processes"]), ("recovery", 0))
            self.assertIn("sbx stop", self.errors.getvalue())
            with self.assertRaisesRegex(SystemExit, "monitor"):
                self.cli("stop", name)
        self.assertEqual(project.read_bytes(), before)
        self.assertTrue(self.root().exists())
        self.assertEqual(self.cli("stop", name), 0)
        self.assertFalse(self.root().exists())

    def test_monitor_retirement_removal_rechecks_after_prompt(self):
        name = self.create_idle_vm()
        generation = self.calls("start")[0][1]
        endpoint = self.state / "operations" / f"{generation}.sock"
        terminal = io.StringIO()
        terminal.isatty = lambda: True

        def answer():
            endpoint.touch()
            return "y\n"

        terminal.readline = answer
        with patch("sys.stdin", terminal), self.assertRaisesRegex(SystemExit, "monitor"):
            self.cli("stop", "--force", name, is_terminal=True)
        self.assertTrue(self.root().exists())
        self.assertTrue(endpoint.exists())

    def test_force_stop_rejects_a_retired_workspace_in_either_flag_position(self):
        self.assertEqual(self.cli("-w", self.workspace), 0)
        name = self.sandbox()
        for flag in ("-f", "--force"):
            for args in ((flag, name), (name[6:18], flag)):
                with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "stale"):
                    self.cli("stop", *args)
        self.assert_retired(1)

    def force_stop(self, target, answer, *, input_tty=True, error_tty=True):
        terminal = io.StringIO()
        terminal.isatty = lambda: input_tty
        terminal.readline = answer if callable(answer) else lambda: answer
        with patch("sys.stdin", terminal):
            return self.cli("stop", target, "--force", is_terminal=error_tty)

    def test_force_stop_confirmation_requires_visible_warning_and_defaults_to_no(self):
        name = self.create_idle_vm()
        short = name[6:18]
        for stream in ("input_tty", "error_tty"):
            with self.subTest(stream=stream), self.assertRaisesRegex(SystemExit, "terminal"):
                self.force_stop(name, "y\n", **{stream: False})
        for answer in ("", "\n", "no\n", "yes", name + "\n", short + "\n", name + " \n", name):
            with self.subTest(answer=answer), self.assertRaisesRegex(SystemExit, "cancelled"):
                self.force_stop(short, answer)
        self.assertFalse(self.calls("stop", "delete"))

        def confirm():
            preview = Text.from_ansi(self.errors.getvalue()).plain
            for detail in (name, "ubuntu", self.workspace.name, "active processes: 0", "end all processes",
                           "background", "descendants", "lose unsaved", "discard", "mounted host",
                           "environments", "[y/N]"):
                self.assertIn(detail.lower(), preview.lower())
            self.assertIn("Stop the entire Workspace? [y/N]", preview)
            self.assertNotRegex(preview, r"\bVMs?\b")
            return "yes\n"

        answer = Mock(side_effect=confirm)
        self.assertEqual(self.force_stop(short, answer), 0)
        answer.assert_called_once()
        self.assert_retired(1)

    def test_force_stop_processes_requires_delivery_of_every_exec_before_stopping(self):
        self.hold_guest("first")
        second = self.process("-w", self.workspace, WAIT="exec", NAME="second")
        self.wait_for(second, "second")
        name = self.sandbox()
        self.assert_each_uncertain_peer_blocks_stop(lambda: self.force_stop(name, "y\n"))
        lock, = (self.home / ".sbx/state").glob("locks/project-*.lock")

        def contend(args):
            if args[0] == "stop":
                with lock.open() as competitor, self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)

        self.container.before = contend
        self.assertEqual(self.force_stop(name, "y\n"), 0)
        self.assert_retired(1)
        self.assert_no_leases()
        self.assertFalse(self.root(-1).exists())
        self.assertEqual(self.cli("-w", self.workspace), 0)
        self.assert_boots(2)

    def test_force_stop_rejects_processes_on_a_stopped_vm(self):
        self.hold_guest()
        row = json.loads(self.disk().read_text())
        row["status"]["state"] = "stopped"
        self.disk().write_text(json.dumps(row))
        name = self.sandbox()
        with self.assertRaisesRegex(SystemExit, "Processes"):
            self.force_stop(name, "y\n")
        self.assertFalse(self.calls("stop", "delete"))

    def test_force_stop_failure_keeps_unresolved_intent_and_verified_exit(self):
        self.hold_guest()
        name = self.sandbox()
        nonce = self.assert_single_guest()[-1]
        self.container.failed_stop_state = "stopped"
        with self.assertRaises(SystemExit) as error:
            self.force_stop(name, "y\n")
        self.assertEqual(error.exception.code, 9)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-stop", None)
        with self.assertRaisesRegex(SystemExit, "unresolved stop"):
            self.cli("-w", self.workspace)
        state = self.home / ".sbx/state"
        record, = state.glob("workspaces/project-*.json")
        self.assertTrue((state / "operations" / f"exit-{nonce}.json").is_file())
        self.assertNotIn(nonce, json.loads(record.read_text())["processes"])

    def test_force_stop_requires_gateway_release_before_confirming_success(self):
        name = self.create_idle_vm()
        lease = self.home / ".sbx/state" / "operations" / f"network-{self.calls('start')[-1][1]}.lease"
        with lease.open("x") as gateway, patch("sbx.workspace.persistent.time") as clock:
            lease.chmod(0o600)
            fcntl.flock(gateway, fcntl.LOCK_EX | fcntl.LOCK_NB)
            clock.monotonic.side_effect = (0, float("inf"))
            with self.assertRaisesRegex(SystemExit, "network"):
                self.force_stop(name, "y\n")
            self.assertTrue(lease.exists())
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "unresolved-stop", None)

    def test_force_stop_rechecks_same_workspace_after_another_run_during_confirmation(self):
        name = self.create_idle_vm()
        lock, = (self.home / ".sbx/state").glob("locks/project-*.lock")

        def restart():
            with lock.open() as competitor:
                fcntl.flock(competitor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.cli("stop", name), 0)
            self.assertNotEqual(self.create_idle_vm(), name)
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "stale"):
            self.force_stop(name, restart)
        self.assertEqual(self.cli("ls", self.sandbox(-1), "--format", "json"), 0)
        self.assert_inventory_row(self.sandbox(-1), "recovery", 0)

    def test_force_stop_rechecks_leases_after_waiting_for_exec_delivery(self):
        first, _ = self.hold_guest()
        name = self.sandbox()

        def lose_launcher(args):
            if args[0] == "status":
                first.kill()
                self.finish(first, -9)

        self.container.before = lose_launcher
        with self.assertRaisesRegex(SystemExit, "uncertain"):
            self.force_stop(name, "y\n")
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "recovery", None)

    def test_force_stop_rechecks_ownership_after_waiting_for_exec_delivery(self):
        self.hold_guest()
        name = self.sandbox()

        def replace(args):
            if args[0] == "status":
                row = json.loads(self.disk().read_text())
                row["configuration"]["labels"] = {}
                self.disk().write_text(json.dumps(row))

        self.container.before = replace
        with self.assertRaisesRegex(SystemExit, "verify"):
            self.force_stop(name, "y\n")
        self.assertFalse(self.calls("stop", "delete"))

    def test_force_stop_rechecks_ownership_index_after_waiting_for_exec_delivery(self):
        self.hold_guest()
        name = self.sandbox()
        index = self.home / ".sbx/state/workspaces" / f"{name}.json"

        def replace_index(args):
            if args[0] == "status":
                index.write_text("{}")

        self.container.before = replace_index
        with self.assertRaisesRegex(SystemExit, "ownership"):
            self.force_stop(name, "y\n")
        self.assertFalse(self.calls("stop", "delete"))

    def test_force_stop_rejects_replaced_peer_even_with_same_count(self):
        first, release = self.hold_guest("first")
        self.hold_guest("remaining")
        name = self.sandbox()

        def replace_peer():
            release.unlink()
            self.finish(first, 0)
            with patch("subprocess.Popen", spawn):
                self.hold_guest("replacement")
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "changed"):
            self.force_stop(name, replace_peer)
        self.assertFalse(self.calls("stop", "delete"))
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 2)

    def test_force_stop_late_transport_failure_cannot_quarantine_a_new_run(self):
        self.assert_retired_guest(transport="-9", status=125)

    def test_force_stop_late_return_cannot_read_a_receipt_on_a_new_run(self):
        self.assert_retired_guest(transport="0", status=125)

    def assert_retired_guest(self, *, transport, status):
        first, release = self.hold_guest("first", TRANSPORT=transport)
        name = self.sandbox()
        self.assertEqual(self.force_stop(name, "y\n"), 0)
        replacement, end = self.hold_guest("replacement")
        before = self.calls("stop", "delete", "exec")
        release.unlink()
        _, errors = first.communicate(timeout=4)
        self.assertEqual(self.calls("stop", "delete", "exec"), before)
        self.assertEqual(first.returncode, status, errors)
        self.assertNotRegex(errors, "recover|uncertain|cleanup failed|Traceback")
        self.assertNotEqual(self.sandbox(-1), name)
        name = self.sandbox(-1)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1)
        end.unlink()
        self.finish(replacement, 0)
        self.assert_no_leases()

    def test_force_stop_late_finish_after_receipt_cannot_clean_up_the_next_run(self):
        self.hold_guest("old")
        project, = (self.home / ".sbx/state").glob("workspaces/project-*.json")
        original = json.loads(project.read_text())
        name = original["instance"]["id"]
        self.assertEqual(self.force_stop(name, "y\n"), 0)
        self.hold_guest("new")
        before = self.calls("exec", "stop", "delete")
        self.assertFalse(self.reconcile(ownership.Scope(name, original["run_id"])))
        self.assertEqual(self.calls("exec", "stop", "delete"), before)
        self.assertNotEqual(self.sandbox(-1), name)
        name = self.sandbox(-1)
        self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
        self.assert_inventory_row(name, "running", 1)

    def test_stop_idle_owned_disk_without_workspace_or_image(self):
        name = self.create_idle_vm()
        self.workspace.rename(self.home / "moved")
        for tag in self.home.glob("tag-*"):
            tag.unlink()
        for target in (name[:-1], "sbx-p-" + "0" * 32, "sbx-invalid"):
            with self.subTest(target=target), self.assertRaises(SystemExit):
                self.cli("stop", target)
        self.assertEqual(self.cli("stop", name), 0)
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", name)
        self.assert_retired(1)

    def test_management_id_syntax_is_exact_before_runtime_setup(self):
        short = "012345abcdef"
        for args in (("stop",), ("stop", "-f"), ("stop", "--force")):
            for value in (short[:-1], short + "0", short.upper(), short[:-1] + "g", "０" + short[1:],
                          "sbx-p-" + short, "a" * 32, "sbx-p-" + "A" * 32, "sbx-p-" + "a" * 31):
                with self.subTest(args=args, value=value), self.assertRaises(SystemExit) as error:
                    self.cli(*args, value)
                self.assertEqual(error.exception.code, 2)
        self.run_container.assert_not_called()

    def test_unknown_management_ids_never_target_a_vm(self):
        for args in (("stop",), ("stop", "-f"), ("stop", "--force")):
            for value in ("a" * 12, "sbx-p-" + "a" * 32):
                with self.subTest(args=args, value=value), self.assertRaisesRegex(SystemExit, "unknown"):
                    self.cli(*args, value)
        self.assertEqual(self.calls("inspect", "stop", "delete"), [])

    def test_short_id_stops_only_the_matching_idle_disk_by_full_id(self):
        name = self.create_idle_vm()
        other = self.home / "other-workspace"
        other.mkdir()
        with patch.object(self, "workspace", other):
            self.create_idle_vm("codex")
        state = self.home / ".sbx/state"
        for filename in (f"{name}.json.bak", f"{name[:-1]}.json", f"{name[:-1]}g.json"):
            (state / "workspaces" / filename).touch()
        before = self.calls("stop", "delete")
        self.assertEqual(self.cli("stop", name.removeprefix("sbx-p-")[:12]), 0)
        run = self.calls("start")[0][1]
        self.assertEqual(self.calls("stop", "delete"), [*before, ["stop", run], ["delete", run]])

    def confirm(self, *args, answer=None, rejection=None, **env):
        master, terminal = os.openpty()
        try:
            child = self.process(*args, stdin=terminal, stderr=terminal, **env)
            name = args[-1]
            response = "y" if answer is None else answer
            os.write(master, (response + "\n").encode())
            child.communicate(timeout=5)
            self.assertTrue(select.select([master], [], [], 1)[0])
            stderr = os.read(master, 16384).decode()
            self.assertEqual(child.returncode, 1 if rejection else 0, stderr)
            self.assertIn(name, stderr)
            if rejection:
                self.assertIn(rejection, stderr)
            return stderr
        finally:
            os.close(master)
            os.close(terminal)

    def test_terminal_confirmation_previews_the_target_and_consequences_on_stderr(self):
        workspace = self.workspace.rename(self.home / "한 글 [red]x\n\x1b[2J-end")
        self.enable_roots()
        self.lose_owner(workspace)
        name = self.sandbox()
        master, terminal = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, terminal)
        termios.tcsetwinsize(terminal, (24, 200))
        child = self.process("stop", "--force", name[6:18], stdin=terminal, stderr=terminal, NO_COLOR="1")
        os.write(master, b"no\n")
        stdout, _ = child.communicate(timeout=5)
        self.assertEqual((child.returncode, stdout), (1, ""))
        self.assertTrue(select.select([master], [], [], 1)[0])
        output = os.read(master, 4096).decode().replace("\r\n", "\n")
        self.assertNotIn("\x1b", output)
        preview, warning, rest = output.partition("WARNING")
        self.assertTrue(warning, output)
        header, row = preview.splitlines()[-2:]
        self.assertEqual(header.split(), ["ID", "IMAGE", "TRUST", "STATE", "WORKSPACE"])
        self.assertEqual(row.rstrip().split(maxsplit=4), [
            name, "ubuntu", "host", "running", r"~/한 글 [red]x\n\x1b[2J-end",
        ])
        question = "[y/N] "
        message, prompt, result = rest.partition(question)
        self.assertTrue(prompt, rest)
        for word in ("kill", "unseen jobs", "discard", "mounted host"):
            self.assertIn(word, message)
        self.assertIn("cancelled", result)
        self.assertTrue(self.root().exists())
        self.confirm("stop", "--force", name)
        self.assertFalse(self.root().exists())

    def test_terminal_confirmation_highlights_only_the_warning_label(self):
        name = self.create_idle_vm()
        with (
            patch.dict(os.environ, {"HOME": str(self.home), "TERM": "xterm"}, clear=True),
            patch("sys.stdin", io.StringIO("no\n")) as answer, patch.object(answer, "isatty", return_value=True),
            self.assertRaisesRegex(SystemExit, "cancelled"),
        ):
            self.cli("stop", "--force", name, is_terminal=True)
        preview = Text.from_ansi(self.errors.getvalue())
        self.assertEqual(preview.plain.count("WARNING:"), 1)
        self.assert_color(preview, "WARNING:", "yellow")
        self.assertTrue(preview.get_style_at_offset(Console(), preview.plain.index("WARNING:")).bold)
        self.assertIsNone(preview.get_style_at_offset(Console(), preview.plain.index("discard")).color)
        self.assertTrue(self.root().exists())

    def test_failed_preview_does_not_consume_consent_or_remove_the_disk(self):
        name = self.create_idle_vm()
        for failure in (BrokenPipeError("disconnected"), None):
            answer = io.StringIO(name + "\n")
            errors = io.StringIO()
            write = errors.write
            has_preview_failed = False

            def fail_preview(text):
                nonlocal has_preview_failed
                if has_preview_failed or "ubuntu" not in text:
                    return write(text)
                has_preview_failed = True
                if failure is not None:
                    raise failure
                return 0

            with self.subTest(failure=failure):
                with (
                    patch("sys.argv", ["sbx", "stop", "--force", name]), patch("sys.stdin", answer),
                    patch.object(answer, "isatty", return_value=True), redirect_stderr(errors),
                    patch.object(errors, "isatty", return_value=True), patch.object(errors, "write", fail_preview),
                    self.assertRaises(SystemExit),
                ):
                    sbx.main()
                self.assertTrue(has_preview_failed)
                self.assertEqual(answer.tell(), 0)
                self.assertTrue(self.root().exists())

    def test_incomplete_confirmation_does_not_read_consent(self):
        name = self.create_idle_vm()
        for terminal in (True, False):
            for part in ("discard", "[y/N]"):
                answer = io.StringIO(name + "\n")
                with (
                    self.subTest(terminal=terminal, part=part), patch("sys.argv", ["sbx", "stop", "--force", name]),
                    patch("sys.stdin", answer), patch.object(answer, "isatty", return_value=True),
                    redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=terminal),
                    patch.object(errors, "write", side_effect=lambda text: len(text) - int(part in text)),
                    self.assertRaises(SystemExit),
                ):
                    sbx.main()
                self.assertEqual(answer.tell(), 0)
                self.assertTrue(self.root().exists())

    def test_short_id_recovery_requires_visible_consent_before_removal(self):
        self.lose_owner(self.workspace)
        name = self.sandbox()
        short = name[6:18]
        before = self.calls("exec", "stop", "delete")
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.force_stop(short, "y\n", error_tty=False)
        for answer in ("\n", short + "\n"):
            with self.assertRaisesRegex(SystemExit, "cancelled"):
                self.force_stop(short, answer)
        self.assertEqual(self.calls("exec", "stop", "delete"), before)

        def accept():
            preview = Text.from_ansi(self.errors.getvalue()).plain
            for detail in (name, self.workspace.name, "Recorded Processes: 1", "unseen jobs", "descendants",
                           "unsaved work", "discard", "[y/N]"):
                self.assertIn(detail, preview)
            return "y\n"

        self.assertEqual(self.force_stop(short, accept), 0)
        self.assertFalse(self.root().exists())
        self.assertEqual(self.calls("status")[-1][1], self.calls("release")[0][1])
        self.assert_retired(1)
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", short)

    def test_force_stop_cannot_switch_from_live_to_lost_during_confirmation(self):
        child, _ = self.hold_guest()

        def lose_launcher():
            child.kill()
            self.finish(child, -9)
            return "y\n"

        with self.assertRaisesRegex(SystemExit, "changed|uncertain"):
            self.force_stop(self.sandbox(), lose_launcher)
        self.assertFalse(self.calls("clean", "stop", "delete"))

    def test_short_id_cannot_alias_a_replacement_disk(self):
        self.assertEqual(self.cli("-w", self.workspace), 0)
        previous = self.sandbox()
        self.assertFalse(self.root().exists())
        name = self.create_idle_vm()
        short = name.removeprefix("sbx-p-")[:12]
        # Put the retired disk's reservation under a deliberately colliding ID.
        state = self.home / ".sbx/state"
        retired = name[:-1] + ("1" if name.endswith("0") else "0")
        (state / "workspaces" / f"{previous}.json").rename(state / "workspaces" / f"{retired}.json")
        self.assertEqual(self.cli("ls", "-q"), 0)
        self.assertEqual(self.output.getvalue().splitlines(), [name])
        self.assertEqual(self.cli("ls", short), 1)
        self.assertIn("ambiguous", self.errors.getvalue())
        self.assertFalse(self.output.getvalue())
        for width in (120, 80, 48, 32):
            with self.subTest(width=width):
                table = self.terminal_inventory(width).plain
                self.assertIn(name, table.split())
                self.assertNotIn(retired, table)
                for label in ("ID", "STATE", "PROCESSES", "WORKSPACE", "recovery"):
                    self.assertIn(label, table)
        before = self.calls("inspect", "stop", "delete")
        for args in (("stop",), ("stop", "-f"), ("stop", "--force")):
            with self.subTest(args=args), self.assertRaisesRegex(SystemExit, "ambiguous"):
                self.cli(*args, short)
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", retired)
        self.assertEqual(self.calls("inspect", "stop", "delete"), before)
        self.assertEqual(self.cli("stop", name), 0)
        self.assertFalse(self.root(-1).exists())

    def test_short_id_stop_cannot_race_a_new_reservation(self):
        name = self.create_idle_vm()
        short = name.removeprefix("sbx-p-")[:12]
        state = self.home / ".sbx/state"

        def compete(args):
            if args[0] == "inspect":
                (state / "workspaces" / f"sbx-p-{short}{'0' * 20}.json").touch(mode=0o600, exist_ok=False)

        self.container.before = compete
        with self.assertRaisesRegex(SystemExit, "ambiguous"):
            self.cli("stop", short)
        self.assertFalse(self.calls("stop", "delete"))

    def test_short_id_rechecks_reservations_after_confirmation(self):
        name = self.create_idle_vm()
        short = name[6:18]
        state = self.home / ".sbx/state"
        project, = state.glob("locks/project-*.lock")

        def add_collision():
            with (state / "locks/images.lock").open() as images, project.open() as disk:
                fcntl.flock(images, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (state / "workspaces" / f"sbx-p-{short}{'0' * 20}.json").touch(mode=0o600, exist_ok=False)
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "ambiguous"):
            self.force_stop(short, add_collision)
        self.assertTrue(self.root().exists())
        self.assertFalse(self.calls("stop", "delete"))

    def test_force_stop_requires_tty_and_confirmation_never_follows_replacement(self):
        file = self.workspace / "keep"
        file.write_text("unchanged")
        self.create_idle_vm()
        name = self.sandbox()
        moved = self.workspace.rename(self.home / "moved")
        with patch("sys.stdin", io.StringIO(name + "\n")), self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("stop", "--force", name)
        for answer in ("no", name[6:18], name[:-1], name + " "):
            self.confirm("stop", "--force", name, answer=answer, rejection="cancelled")
            self.assertTrue(self.root().exists())
        self.confirm("stop", "--force", name)
        self.assertEqual(self.cli("ls"), 0)
        self.assertEqual(self.output.getvalue().splitlines(), [])
        moved.rename(self.workspace)
        self.assertEqual(file.read_text(), "unchanged")
        self.create_idle_vm()
        self.assertNotEqual(name, self.sandbox(-1))
        with self.assertRaisesRegex(SystemExit, "stale"):
            self.cli("stop", "--force", name)
        self.assertFalse(self.root().exists())
        self.assertTrue(self.root(-1).exists())

    def test_recovery_requires_no_live_peer_confirmed_exec_start_and_explicit_consent(self):
        first = self.process("ubuntu", "-w", self.workspace, WAIT="exec", NAME="pending")
        self.wait_for(first, "pending")
        self.lose_owner(self.workspace)
        name = self.sandbox()
        for args in (("stop",), ("stop", "-f"), ("stop", "--force")):
            for target in (name, name.removeprefix("sbx-p-")[:12]):
                with self.subTest(args=args, target=target), self.assertRaisesRegex(SystemExit, "active"):
                    self.cli(*args, target)
        first.kill()
        self.finish(first, -9)
        with self.assertRaisesRegex(SystemExit, "uncertain"):
            self.cli("stop", name)
        owners = [r["process"] for _, r in self.calls("release")]
        self.assertEqual(len(set(owners)), 2)
        for process in owners:
            def refuse(args):
                if args[0] == "status":
                    self.container.receipt = b"" if args[1]["process"] == process else None

            terminal = io.StringIO("y\n")
            terminal.isatty = lambda: True
            with (patch.object(self.container, "before", refuse), patch("sys.stdin", terminal),
                  self.assertRaisesRegex(SystemExit, "workspace reply")):
                self.cli("stop", "--force", name, is_terminal=True)
            self.container.receipt = None
            self.assertFalse(self.calls("clean", "stop", "delete"))
        with patch("sys.stdin", io.StringIO(name + "\n")), self.assertRaisesRegex(SystemExit, "terminal"):
            self.cli("stop", "--force", name)
        self.confirm("stop", "--force", name, answer=name[:-1], rejection="cancelled")
        self.assertEqual(self.calls("stop", "delete"), [])
        self.confirm("stop", "--force", name)
        self.assert_retired(1)
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assert_boots(2)

    def test_arrival_during_last_stop_waits_then_starts_fresh(self):
        leaving = self.process("ubuntu", "-w", self.workspace, WAIT="exec stop")
        running = self.wait_for(leaving, "exec")
        name = self.sandbox()
        state = self.home / ".sbx/state"
        key = json.loads((state / "workspaces" / f"{name}.json").read_text())["key"]
        lock = state / "locks" / f"{key}.lock"
        with lock.open() as competitor:
            running.unlink()
            stopping = self.wait_for(leaving, "stop")
            self.assertTrue(os.path.samefile(competitor.fileno(), lock))
            with self.assertRaises(BlockingIOError):
                fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            joining = self.process("ubuntu", "-w", self.workspace, OBSERVE_PROJECT_LOCK=str(lock))
            self.wait_for(joining, "contended")
            stopping.unlink()
            self.finish(leaving, 0)
            self.finish(joining, 0)
            self.assertTrue(os.path.samefile(competitor.fileno(), lock))
            fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.assert_boots(2)

    def test_late_mutation_after_owner_death_never_implicitly_unblocks_reuse(self):
        for action in ("create", "start", "stop", "delete"):
            with self.subTest(action=action):
                directory = self.home / ("project-" + action)
                directory.mkdir()
                verb = "workspace-create" if action == "create" else action
                child = self.process("ubuntu", "-w", directory, WAIT=verb, NAME=action)
                self.wait_for(child, action)
                child.kill()
                self.finish(child, -9)
                request = self.calls(verb)[-1]
                name = self.sandbox(-1)
                for phase in ("pending", "arrived"):
                    if phase == "arrived":
                        if action == "create":
                            self.container(["/fake/sbx-runtime", "workspace-create"], input=json.dumps(request[1]).encode())
                        else:
                            self.container(["/fake/container", *request], cwd=directory)
                    before = self.calls("workspace-create", "create", "start", "exec", "stop", "delete")
                    self.assertEqual(self.cli("ls", name, "--format", "json"), 0)
                    self.assert_inventory_row(name, f"unresolved-{action}", None, workspace=directory)
                    for args in (("ubuntu", "-w", directory), ("stop", name), ("stop", name, "--force")):
                        with self.assertRaisesRegex(SystemExit, action):
                            self.cli(*args)
                    self.assertEqual(self.calls("workspace-create", "create", "start", "exec", "stop", "delete"), before)

    def test_replacement_during_start_rolls_back_only_unlaunched_process(self):
        def replace(args):
            if args[0] == "start":
                self.workspace.rename(self.home / "moved")
                self.workspace.mkdir()

        self.container.before = replace
        with self.assertRaises(SystemExit):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertFalse(self.calls("exec"))
        self.assert_retired(1)
        self.assertEqual(len(self.calls("stop")), 1)

    def test_client_spawn_failure_is_not_a_pending_guest(self):
        def fail_spawn(args):
            if args[0] == "attach":
                raise OSError("client could not start")

        self.container.before = fail_spawn
        with self.assertRaisesRegex(SystemExit, "client could not start"):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(len(self.calls("stop")), 1)
        self.container.before = lambda args: None
        self.assertEqual(self.cli("ubuntu", "-w", self.workspace), 0)
        self.assertEqual(len(self.calls("workspace-provision")), 2)
        self.assertEqual(list((self.home / ".sbx/state").glob("operations/*.lease")), [])

    def test_exit_receipt_for_another_process_is_not_accepted(self):
        def substitute_receipt(args):
            if args[:2] == ["exec", "-it"]:
                process = args[-1]
                self.assertRegex(process, r"^[0-9a-f]{32}$")
                receipt = self.home / ".sbx/state/operations" / f"exit-{process}.json"
                receipt.write_text(json.dumps({"binding": "b" * 64, "exit": 0}))
                receipt.chmod(0o600)

        self.container.before = substitute_receipt
        with self.assertRaisesRegex(SystemExit, "uncertain"):
            self.cli("ubuntu", "-w", self.workspace)
        self.assertEqual(self.calls("stop", "delete"), [])

    def test_bad_or_hung_receipt_is_not_an_exit(self):
        for index, receipt in enumerate((b"", b"other 1\n", b"0" * 200, b"hang", b"private-marker")):
            directory = self.home / str(index)
            directory.mkdir()
            self.container.receipt = receipt
            with self.subTest(receipt=receipt), self.assertRaises(KeyboardInterrupt):
                with patch.object(self.container, "before", interrupt_second_status()):
                    self.cli("ubuntu", "-w", directory)
            self.assertIn("uncertain", self.errors.getvalue())
            self.assertNotIn("private-marker", self.errors.getvalue())
        self.assertEqual(self.calls("stop", "delete"), [])
