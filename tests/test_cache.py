from contextlib import ExitStack
from dataclasses import replace
import fcntl
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.cache import _seed, clone_bundle, prepare_bundle, select_bundles
from sbx.cli import main
from sbx.host_cas import HostCAs
from sbx.image.definitions import workspace_image_name
from sbx.image.generations import record_current
from sbx.image.trust import variant_key
from sbx.runtime.disk import Disk, runtime_disk_ids
from sbx.runtime.workspace import Workspace, provision
from sbx.state import read_state, state_lock, write_state
from test_disk import CONTAINER, GENERATION, INSTANCE, SANDBOX


SEED = "sbx-s-" + "c" * 32


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.locks = self.enterContext(ExitStack())
        self.state = self.locks.enter_context(state_lock("images"))
        self.cache = self.home / ".sbx/cache"
        self.path = self.cache / "staging" / SEED / "disk.ext4"

    def make_seed(self):
        for directory in (self.cache, self.cache / "staging", self.path.parent):
            directory.mkdir(mode=0o700)
        self.path.touch(mode=0o600)
        info = self.path.stat()
        return {"device": info.st_dev, "inode": info.st_ino}

    def test_builtin_bundle_tracks_only_published_pins_and_rechecks_host_generations(self):
        record_current(self.state, "ubuntu", GENERATION, "0" * 64)
        agent = {"stage": "sbx/pi:" + "f" * 32,
                 "identity": GENERATION["identity"] | {"index": "sha256:" + "d" * 64, "command": ["pi"]}}
        with patch("sbx.cache.verify_launch_images") as verify:
            first, = select_bundles(CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None)
            self.assertEqual(first.scope, "builtin")
            self.assertEqual(first.images, {"ubuntu": GENERATION})
            record_current(self.state, "pi", agent, "1" * 64)
            verify.reset_mock()
            second, = select_bundles(CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None)
            self.assertEqual(second.images, {"ubuntu": GENERATION, "pi": agent})
            self.assertNotEqual(first.generation, second.generation)
            self.assertCountEqual([call.args[3] for call in verify.call_args_list], [GENERATION, agent])
            verify.side_effect = SystemExit("retagged")
            with self.assertRaisesRegex(SystemExit, "retagged"):
                select_bundles(CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None)
            verify.side_effect = None
            with self.assertRaises(SystemExit):
                select_bundles(CONTAINER, self.state, "ubuntu", agent, agent, None)

    def test_global_and_workspace_generations_bind_the_builtin_parent_scope_and_storage_contract(self):
        seen = set()
        with patch("sbx.cache.verify_launch_images"), patch(
            "sbx.image.selection.resolve_generation", return_value=(GENERATION, GENERATION),
        ):
            for name in ("ruby", "workspace-" + "1" * 48, "workspace-" + "2" * 48):
                pin = GENERATION | {"stage": f"sbx/{name}:" + "2" * 32}
                record_current(self.state, name, pin, "2" * 64)
                parent, child = select_bundles(CONTAINER, self.state, name, pin, pin, None)
                self.assertEqual(parent.images, {"ubuntu": GENERATION})
                self.assertEqual(child.images, {"ubuntu": GENERATION, name: pin})
                self.assertEqual(child.scope, "global/ruby" if name == "ruby" else "workspace/" + name)
                self.assertEqual(child.parent, parent.generation)
                self.assertNotIn(child.generation, seen)
                seen.add(child.generation)
                for field in ("format", "abi", "platform", "snapshotter", "parent", "scope"):
                    self.assertNotEqual(replace(child, **{field: "different"}).generation, child.generation)
            with self.assertRaises(SystemExit):
                select_bundles(CONTAINER, self.state, "../ruby", pin, pin, None)

    def test_only_the_published_matching_ca_variant_can_replace_a_workload_not_its_anchor(self):
        roots = HostCAs((b"test root",))
        key = variant_key("ubuntu", GENERATION, roots.fingerprint)
        identity = GENERATION["identity"]
        trusted = {"stage": f"sbx/sbx-trust:{key}-" + "3" * 32,
                   "identity": identity | {"layers": [*identity["layers"], "sha256:" + "e" * 64]}}
        record_current(self.state, "ubuntu", GENERATION, "0" * 64)
        args = CONTAINER, self.state, "ubuntu", GENERATION
        with patch("sbx.cache.verify_launch_images") as verify:
            with self.assertRaises(SystemExit):
                select_bundles(*args, trusted, roots)
            write_state(self.state, "images", "trust-" + key, trusted)
            ordinary, = select_bundles(*args, GENERATION, None)
            variant, = select_bundles(*args, trusted, roots)
            self.assertEqual(variant.anchor, GENERATION)
            self.assertEqual(variant.images, {"ubuntu": trusted})
            self.assertNotEqual(variant.generation, ordinary.generation)
            self.assertEqual(verify.call_args.args[1:], (GENERATION, "ubuntu", trusted))
            self.assertEqual(verify.call_args.kwargs, {"base": GENERATION, "trust": roots.fingerprint})
            for selected, certificates in ((trusted, None), (GENERATION, roots), (trusted, HostCAs((b"other",)))):
                with self.subTest(selected=selected), self.assertRaises(SystemExit):
                    select_bundles(*args, selected, certificates)

    def seed_boundary(self):
        events = []
        self.requests = []
        self.placeholders = []
        self.replies = {"bootstrap": {"state": "ready"}, "shutdown": {"state": "stopped"},
                        "inventory": {"state": "ready", "slots": [], "containers": []}}
        self.running = None

        def create(vm):
            events.append("create")
            # Apple Container needs an exclusive lock on the block itself during boot.
            with vm.disk.path.open("r+b") as block:
                fcntl.flock(block, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(vm.instance.generation, GENERATION)
            self.assertFalse(vm.instance.forward_agent or vm.instance.mounts)
            workspace = vm.instance.workspace
            self.placeholders.append(workspace)
            self.assertFalse(workspace.is_relative_to(self.home / ".sbx"))
            self.assertEqual(workspace.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(workspace.iterdir()), [workspace / ".sbx"])
            self.assertEqual(list((workspace / ".sbx").iterdir()), [])
            self.running = "stopped"

        def transition(vm, action):
            events.append(action)
            self.running = {"start": "running", "stop": "stopped", "delete": None}[action]

        def upload(vm, script, path, size, *, input):
            self.assertEqual(self.running, "running")
            self.requests.append(json.loads(input))

        def native(vm, action, *, operation):
            if action == "invoke":
                events.append(self.requests[-1]["action"])
                return {"state": "completed"}
            if action == "inventory":
                events.append("inventory")
                return self.replies["inventory"]
            self.assertEqual(action, "observe")
            request = self.requests[-1]
            if request["action"] == "prepare-image" and "prepare-image" not in self.replies:
                identity = request["identity"]
                return {"state": "prepared", "identity": identity, "parent": identity["layers"][0]}
            return self.replies[request["action"]]

        for method, callback in (("create", create), ("transition", transition), ("inspect", lambda vm: self.running),
                                 ("install", lambda vm: events.append("install")), ("_root", upload), ("_native", native)):
            self.enterContext(patch.object(Workspace, method, callback))
        self.export = self.enterContext(patch.object(Workspace, "_transfer_image"))
        return events

    def storage_boundary(self):
        self.events = self.seed_boundary()
        self.detach = {"state": "absent"}
        self.sources = []
        self.enterContext(patch("sbx.cache.verify_launch_images"))
        self.enterContext(patch("sbx.image.selection.resolve_generation", return_value=(GENERATION, GENERATION)))
        record_current(self.state, "ubuntu", GENERATION, "0" * 64)
        self.enterContext(patch("sbx.runtime.disk._invoke", self.native))

    def native(self, action, sandbox, **fields):
        if action == "workspace-detached":
            self.events.append("detach")
            self.assertIsNone(self.running)
            return self.detach
        self.assertEqual(action, "workspace-provision")
        self.assertEqual(fields["generation"], GENERATION)
        source = fields.get("source")
        self.sources.append(source)
        if sandbox == SANDBOX:
            directory = self.home / ".sbx/runtime" / sandbox
            directory.parent.mkdir(mode=0o700, exist_ok=True)
            directory.mkdir(mode=0o700)
        else:
            directory = self.cache / "staging" / sandbox
        path = directory / "disk.ext4"
        path.touch(mode=0o600, exist_ok=False)
        if source:
            original = self.cache / "prepared" / source["bundle"] / "disk.ext4"
            path.write_bytes(original.read_bytes())
        else:
            # Small synthetic image with ext4 superblock fields. Swift tests use the actual formatter.
            data = bytearray(8192)
            struct.pack_into("<I", data, 1024 + 4, 8)
            struct.pack_into("<HH", data, 1024 + 56, 0xef53, 1)
            struct.pack_into("<I", data, 1024 + 92, 4)
            path.write_bytes(data)
        info = path.stat()
        return {"device": info.st_dev, "inode": info.st_ino}

    def test_publishes_immutable_verified_bundle_only_after_detachment_and_reuses_it(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        result = prepare_bundle(*args)
        self.assertEqual(self.events[-3:], ["stop", "delete", "detach"])
        directory = self.cache / "prepared/builtin" / result.generation
        self.assertCountEqual(os.listdir(directory), ["disk.ext4", "manifest.json"])
        for path in directory.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o400)
        manifest = json.loads((directory / "manifest.json").read_bytes())
        self.assertEqual(manifest["bundle"]["images"], {"ubuntu": GENERATION})
        self.assertEqual(manifest["disk"]["inode"], (directory / "disk.ext4").stat().st_ino)
        self.assertEqual(prepare_bundle(*args), result)
        self.assertEqual(self.sources, [None])
        self.assertFalse((self.home / ".sbx/runtime").exists())
        self.assertFalse(list((self.cache / "staging").iterdir()))

    def command(self, *args):
        self.locks.close()
        self.output, self.error = StringIO(), StringIO()
        with patch("sys.argv", ["sbx", *args]), patch("sys.stdout", self.output), patch("sys.stderr", self.error), \
                patch("sbx.cli.get_container", side_effect=AssertionError("unexpected launch")):
            self.assertEqual(main(), 0)
        return self.output.getvalue()

    def test_cache_ls_has_its_own_help_and_does_not_prepare_on_an_empty_host(self):
        with self.assertRaises(SystemExit) as result:
            self.command("--help")
        self.assertEqual(result.exception.code, 0)
        self.assertIn("sbx cache ls", self.output.getvalue())
        self.assertIn("sbx cache prune", self.output.getvalue())
        with self.assertRaises(SystemExit) as result:
            self.command("cache", "ls", "--help")
        self.assertEqual(result.exception.code, 0)
        self.assertIn("shared", self.output.getvalue())
        with self.assertRaises(SystemExit) as result:
            self.command("cache", "prune", "--help")
        self.assertEqual(result.exception.code, 0)
        self.assertIn("--all", self.output.getvalue())
        self.assertNotRegex(self.output.getvalue(), r"(?i)\b(?:VMs?|snapshots?|disks?)\b")
        headers = ["SOURCE", "NAME", "ALLOCATED", "EXCLUSIVE", "LAST", "USED"]
        self.assertEqual(self.command("cache", "ls").split(), headers)
        self.assertFalse(self.cache.exists())
        for args in ((), ("ls", "--all"), ("prune", "--al"), ("ls", "extra"), ("prune", "--force")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as result:
                self.command("cache", *args)
            self.assertEqual(result.exception.code, 2)

    def prepared(self, name="ubuntu", workspace=None):
        pin = GENERATION
        if name != "ubuntu":
            pin = GENERATION | {"stage": f"sbx/{name}:" + "a" * 32}
            record_current(self.state, name, pin, "a" * 64)
        result = prepare_bundle(CONTAINER, self.state, name, pin, pin, None, workspace=workspace)
        return self.cache / "prepared" / result.scope / result.generation

    def test_cache_commands_do_not_create_state_on_an_empty_host(self):
        self.locks.close()
        for command in ("ls", "prune"):
            with self.subTest(command=command), TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
                self.command("cache", command)
                self.assertFalse((Path(home) / ".sbx").exists())
        self.assertFalse((self.home / ".sbx/state/locks/prepared.lock").exists())
        self.command("cache", "ls")
        self.assertFalse((self.home / ".sbx/state/locks/prepared.lock").exists())

    def test_cache_commands_do_not_follow_an_aliased_private_root_or_recreate_missing_state(self):
        self.storage_boundary()
        directory = self.prepared()
        self.locks.close()
        private = self.home / ".sbx"
        saved = private.rename(self.home / "saved")
        private.symlink_to(saved)
        for command in ("ls", "prune"):
            with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
                self.command("cache", command)
        private.unlink()
        saved.rename(private)
        state = private / "state"
        state.rename(self.home / "detached-state")
        for command in ("ls", "prune"):
            with self.assertRaisesRegex(SystemExit, "lock"):
                self.command("cache", command)
            self.assertFalse(state.exists())
        self.assertTrue((directory / "disk.ext4").is_file())

    def test_cache_commands_never_recreate_missing_locks_on_existing_cache(self):
        self.storage_boundary()
        directory = self.prepared()
        self.locks.close()
        self.prune_boundary()
        info = (directory / "disk.ext4").stat()
        for name in ("images", "prepared", f"disk-{info.st_dev}-{info.st_ino}"):
            path = self.home / ".sbx/state/locks" / (name + ".lock")
            saved = path.rename(self.home / "saved")
            try:
                if name in ("images", "prepared"):
                    with self.assertRaisesRegex(SystemExit, "lock"):
                        self.command("cache", "ls")
                with self.assertRaisesRegex(SystemExit, "lock"):
                    self.prune("--all")
                self.assertFalse(path.exists())
                self.assertTrue(directory.is_dir())
            finally:
                saved.rename(path)
        self.assertFalse(self.requests)

    def test_cache_ls_reports_each_verified_disk_without_summing_shared_extents(self):
        self.storage_boundary()
        project = self.home / "project\nname"
        project.mkdir()
        info = project.stat()
        with patch("time.time_ns", return_value=10**18):
            builtin = self.prepared()
            self.prepared("ruby")
            self.prepared(workspace_image_name(project, info.st_dev, info.st_ino), project)
        with patch("time.time_ns", return_value=10**18 + 120 * 10**9), \
                patch("sbx.cache_management.exclusive_bytes", side_effect=[1024, 0, None]), \
                patch("sbx.runtime.disk._invoke", side_effect=AssertionError("unexpected service call")):
            lines = self.command("cache", "ls").splitlines()
        self.assertEqual(len(lines), 4)
        allocated = (builtin / "disk.ext4").stat().st_blocks // 2
        self.assertEqual(lines[1].split(), ["builtin", "-", f"{allocated}KiB", "1KiB", "2m", "ago"])
        self.assertEqual(lines[2].split(), ["global", "ruby", f"{allocated}KiB", "0B", "2m", "ago"])
        self.assertEqual(lines[3].split(), ["workspace", r"~/project\nname", f"{allocated}KiB", "?", "2m", "ago"])
        self.assertNotIn("\nname", self.output.getvalue())

    def rewrite_bundle(self, directory, bundle):
        manifest = directory / "manifest.json"
        record = json.loads(manifest.read_bytes())
        record["bundle"] = bundle

        def encode(value):
            return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

        manifest.unlink()
        manifest.write_bytes(encode(record))
        manifest.chmod(0o400)
        return directory.rename(directory.parent / hashlib.sha256(encode(bundle)).hexdigest())

    def test_cache_ls_rejects_a_self_consistent_hash_with_unbound_metadata(self):
        self.storage_boundary()
        directory = self.prepared("ruby")
        original = json.loads((directory / "manifest.json").read_bytes())["bundle"]
        for change in ({"scope": "global/other"}, {"format": True}, {"unknown": 1}, {"trust": "a" * 64},
                       {"parent": "b" * 64}, {"images": {"ubuntu": GENERATION, "ruby": GENERATION}},
                       {"workspace": {"path": "/"}}, {"bases": {"foreign": GENERATION}}, {"images": []},
                       {"images": {"ruby": original["images"]["ruby"]}}):
            with self.subTest(change=change):
                directory = self.rewrite_bundle(directory, original | change)
                with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
                    self.command("cache", "ls")
                self.assertTrue((directory / "disk.ext4").is_file())
        directory = self.rewrite_bundle(directory, {k: v for k, v in original.items() if k != "abi"})
        with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
            self.command("cache", "ls")
        directory = self.rewrite_bundle(directory, original)
        directory.rename(directory.parent / ("f" * 64))
        with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
            self.command("cache", "ls")

    def test_cache_ls_rejects_workspace_path_substitution_and_unsafe_cache_paths(self):
        self.storage_boundary()
        info = self.home.stat()
        name = workspace_image_name(self.home, info.st_dev, info.st_ino)
        directory = self.prepared(name, self.home)
        for entry in (self.cache, directory.parent, directory, directory / "disk.ext4", directory / "manifest.json"):
            with self.subTest(entry=entry):
                target = entry.rename(self.home / "other")
                entry.symlink_to(target)
                try:
                    with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
                        self.command("cache", "ls")
                finally:
                    entry.unlink()
                    target.rename(entry)
        bundle = json.loads((directory / "manifest.json").read_bytes())["bundle"]
        bundle["workspace"]["path"] = "/elsewhere"
        self.rewrite_bundle(directory, bundle)
        with self.assertRaisesRegex(SystemExit, "sbx: .*cache"):
            self.command("cache", "ls")

    def test_cache_ls_never_infers_use_from_file_timestamps_or_foreign_metadata(self):
        self.storage_boundary()
        directory = self.prepared()
        write_state(self.state, "images", "cache-use-" + directory.name,
                    {"disk": {"device": 1, "inode": 2}, "used_ns": 1})
        self.assertEqual(self.command("cache", "ls").split()[-1], "?")

    def test_sealed_cache_release_requires_exact_native_absence(self):
        from sbx.runtime.disk import require_cache_detached
        disk = {"device": 8, "inode": 15}
        for name in (SEED, "builtin/" + "f" * 64):
            with patch("sbx.runtime.disk._invoke", return_value={"state": "absent"}) as invoke:
                require_cache_detached(name, disk)
                invoke.assert_called_once_with("cache-detached", name, disk=disk)
                for reply in ({}, {"state": "absent", "extra": None}, {"state": "running"}, {"state": "stopped"}):
                    invoke.return_value = reply
                    with self.subTest(reply=reply), self.assertRaises(SystemExit):
                        require_cache_detached(name, disk)

    def prune(self, *args, answer="yes\n", terminal=True):
        with patch("sbx.cli.is_terminal_stream", return_value=terminal), patch("sys.stdin") as stream:
            if callable(answer):
                stream.readline.side_effect = answer
            else:
                stream.readline.return_value = answer
            self.command("cache", "prune", *args)
            return self.error.getvalue()

    def prune_boundary(self):
        self.requests = []

        def check(action, name, *, disk):
            self.assertEqual(action, "cache-detached")
            path = self.cache / ("staging" if name.startswith("sbx-s-") else "prepared") / name / "disk.ext4"
            info = path.lstat()
            self.assertEqual(disk, {"device": info.st_dev, "inode": info.st_ino})
            self.assertEqual(info.st_mode & 0o777, 0o400)
            for lock in ("images", "prepared", f"disk-{info.st_dev}-{info.st_ino}"):
                with self.assertRaises(SystemExit), state_lock(lock, wait=False):
                    self.fail("missing prune lock: " + lock)
            self.requests.append(name)
            return self.detach

        self.enterContext(patch("sbx.runtime.disk._invoke", check))

    def test_cache_prune_default_keeps_current_and_all_keeps_the_runtime_and_images(self):
        self.storage_boundary()
        directory = self.prepared()
        bundle, = select_bundles(CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None)
        clone = clone_bundle(self.state, bundle, SANDBOX)
        data = clone.path.read_bytes()
        unrelated = self.home / ".sbx/state" / ("cache-use-" + directory.name + ".json")
        unrelated.write_text("foreign data")
        self.prune_boundary()
        self.assertIn("No", self.prune(terminal=False))
        self.assertTrue(directory.is_dir())
        self.assertFalse(self.requests)

        def approve():
            with state_lock("images", wait=False), state_lock("prepared", wait=False):
                self.assertIn("1 prepared cache", self.error.getvalue())
                self.assertIn("Images and workspace files will be kept", self.error.getvalue())
                self.assertIn("next launch may take longer", self.error.getvalue())
                self.assertIn("[y/N]", self.error.getvalue())
            return "Y\n"

        self.prune("--all", answer=approve)
        self.assertFalse(directory.exists())
        self.assertGreaterEqual(self.requests.count("builtin/" + directory.name), 2)
        self.assertEqual(clone.path.read_bytes(), data)
        self.assertEqual(unrelated.read_text(), "foreign data")
        with state_lock("images") as state:
            self.assertEqual(read_state(state, "images", "image-ubuntu")["current"], GENERATION)
            self.assertIsNone(read_state(state, "images", "cache-use-" + directory.name))

    def test_cache_prune_requires_displayed_terminal_consent_and_an_exact_target_set(self):
        self.storage_boundary()
        directory = self.prepared()
        self.prune_boundary()
        for answer in ("", "\n", "n\n", "yes", "anything\n"):
            with self.subTest(answer=answer), self.assertRaisesRegex(SystemExit, "cancel"):
                self.prune("--all", answer=answer)
            self.assertTrue(directory.is_dir())
        with self.assertRaisesRegex(SystemExit, "terminal"):
            self.prune("--all", terminal=False)
        broken = StringIO()
        with patch.object(broken, "write", return_value=0), patch("test_cache.StringIO", return_value=broken), \
                self.assertRaisesRegex(SystemExit, "display"):
            self.prune("--all")
        self.assertTrue(directory.is_dir())

        def change_use():
            with state_lock("images") as state, state_lock("prepared"):
                key = "cache-use-" + directory.name
                use = read_state(state, "images", key)
                write_state(state, "images", key, use | {"used_ns": use["used_ns"] + 1})
            return "yes\n"

        def replace_manifest():
            manifest = directory / "manifest.json"
            old = manifest.rename(self.home / "manifest")
            manifest.write_bytes(old.read_bytes())
            manifest.chmod(0o400)
            return "y\n"

        for change in (change_use, replace_manifest):
            with self.subTest(change=change), self.assertRaisesRegex(SystemExit, "changed"):
                self.prune("--all", answer=change)
            self.assertTrue((directory / "disk.ext4").exists())

    def test_cache_prune_aborts_on_lock_contention_or_uncertain_detachment(self):
        self.storage_boundary()
        directory = self.prepared()
        self.locks.close()
        self.prune_boundary()
        info = (directory / "disk.ext4").stat()
        for key in ("images", "prepared", f"disk-{info.st_dev}-{info.st_ino}"):
            with self.subTest(key=key), state_lock(key), self.assertRaisesRegex(SystemExit, "lock"):
                self.prune("--all")
        self.assertFalse(self.requests)

        def reattach():
            self.detach = {"state": "running"}
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "release"):
            self.prune("--all", answer=reattach)
        self.assertTrue((directory / "disk.ext4").is_file())
        with self.assertRaisesRegex(SystemExit, "release"):
            self.prune("--all")
        self.assertNotIn("[y/N]", self.error.getvalue())
        self.assertTrue((directory / "disk.ext4").is_file())

    def test_prune_default_obsolete_pins_and_sources_leave_host_data_and_current_cache(self):
        self.storage_boundary()
        current = self.prepared()
        global_disk = self.prepared("ruby")
        project = self.home / "project"
        project.mkdir()
        info = project.stat()
        name = workspace_image_name(project, info.st_dev, info.st_ino)
        workspace_disk = self.prepared(name, project)
        global_definition = self.home / ".sbx/images/ruby/Containerfile"
        local_definition = project / ".sbx/Containerfile"
        for file in (global_definition, local_definition):
            file.parent.mkdir(parents=True)
            file.write_text("FROM ubuntu")
        self.prune_boundary()
        self.assertIn("No", self.prune(terminal=False))
        old = project.rename(self.home / "old")
        project.mkdir()
        user_data = project / "data"
        user_data.write_text("saved work")
        global_definition.unlink()
        self.assertIn("2 prepared caches", self.prune())
        self.assertFalse(global_disk.exists() or workspace_disk.exists())
        self.assertEqual(user_data.read_text(), "saved work")
        self.assertTrue((old / ".sbx/Containerfile").is_file())
        self.assertTrue(global_definition.parent.is_dir())
        self.assertTrue(current.is_dir())
        with state_lock("images") as state:
            agent = GENERATION | {"stage": "sbx/pi:" + "a" * 32}
            record_current(state, "pi", agent, "4" * 64)
        self.prune()
        self.assertFalse(current.exists())

    def test_prune_revalidates_supersession_before_removing_any_target(self):
        self.storage_boundary()
        current = self.prepared()
        child = self.prepared("ruby")
        definition = self.home / ".sbx/images/ruby/Containerfile"
        definition.parent.mkdir(parents=True)
        definition.write_text("FROM ubuntu")
        newer = GENERATION | {"stage": "sbx/ubuntu:" + "b" * 32}
        record_current(self.state, "ubuntu", newer, "b" * 64)
        self.prune_boundary()

        def restore():
            with state_lock("images") as state:
                record_current(state, "ubuntu", GENERATION, "a" * 64)
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "changed"):
            self.prune(answer=restore)
        self.assertTrue(current.exists() and child.exists())
        with state_lock("images") as state:
            record_current(state, "ubuntu", newer, "b" * 64)
        self.assertIn("2 prepared caches", self.prune())
        self.assertFalse(current.exists() or child.exists())
        self.assertEqual(definition.read_text(), "FROM ubuntu")

    def test_prune_only_uses_verified_variant_updates_for_the_same_trust_policy(self):
        self.storage_boundary()
        ordinary = self.prepared()
        roots = HostCAs((b"test root",))
        key = variant_key("ubuntu", GENERATION, roots.fingerprint)
        identity = GENERATION["identity"]
        trusted = {"stage": f"sbx/sbx-trust:{key}-" + "3" * 32,
                   "identity": identity | {"layers": [*identity["layers"], "sha256:" + "e" * 64]}}
        write_state(self.state, "images", "trust-" + key, trusted)
        with patch.object(Workspace, "prepare_image", return_value={"state": "prepared"}):
            bundle = prepare_bundle(CONTAINER, self.state, "ubuntu", GENERATION, trusted, roots)
        variant = ordinary.parent / bundle.generation
        self.prune_boundary()
        self.assertIn("No", self.prune(terminal=False))
        with state_lock("images") as state:
            foreign = trusted | {"stage": "sbx/sbx-trust:" + "d" * 64 + "-" + "f" * 32}
            write_state(state, "images", "trust-" + key, foreign)
        with self.assertRaisesRegex(SystemExit, "trust"):
            self.prune()
        self.assertTrue(variant.exists())
        with state_lock("images") as state:
            write_state(state, "images", "trust-" + key, trusted | {"stage": f"sbx/sbx-trust:{key}-" + "4" * 32})
        self.prune()
        self.assertFalse(variant.exists())
        self.assertTrue(ordinary.exists())

    def test_prune_does_not_accept_trusted_parent_without_a_matching_derived_variant(self):
        self.storage_boundary()
        directory = self.prepared("ruby")
        child = json.loads((directory / "manifest.json").read_bytes())["bundle"]
        manifest = self.cache / "prepared/builtin" / child["parent"] / "manifest.json"
        parent = json.loads(manifest.read_bytes())["bundle"]
        fingerprint = HostCAs((b"test root",)).fingerprint
        key = variant_key("ubuntu", GENERATION, fingerprint)
        identity = GENERATION["identity"]
        trusted = {"stage": f"sbx/sbx-trust:{key}-" + "3" * 32,
                   "identity": identity | {"layers": [*identity["layers"], "sha256:" + "e" * 64]}}
        for data in (parent, child):
            data["images"]["ubuntu"] = trusted
            data["bases"]["ubuntu"] = GENERATION
            data["trust"] = fingerprint
        encoded = json.dumps(parent, sort_keys=True, separators=(",", ":")).encode()
        child["parent"] = hashlib.sha256(encoded).hexdigest()
        bad = self.rewrite_bundle(directory, child)
        self.prune_boundary()
        with self.assertRaisesRegex(SystemExit, "trust"):
            self.prune("--all")
        self.assertTrue(bad.exists())

    def test_prune_pending_publication_is_not_a_replacement(self):
        self.storage_boundary()
        current = self.prepared()
        candidate = GENERATION | {"stage": "sbx/ubuntu:" + "a" * 32}
        write_state(self.state, "images", "image-ubuntu", {
            "previous": GENERATION, "candidate": candidate, "inputs": "f" * 64, "id": "b" * 32,
        })
        self.prune_boundary()
        self.assertIn("No", self.prune(terminal=False))
        self.assertTrue(current.exists())
        self.assertFalse(self.requests)

    def test_prune_incompatible_guest_abi_in_the_known_envelope(self):
        self.storage_boundary()
        current = self.prepared()
        data = json.loads((current / "manifest.json").read_bytes())["bundle"]
        older = self.rewrite_bundle(current, data | {"abi": "sbx-guest-containerd-v0"})
        self.prune_boundary()
        self.prune()
        self.assertFalse(older.exists())

    def test_prune_preserves_unknown_future_cache_even_with_all(self):
        self.storage_boundary()
        current = self.prepared()
        data = json.loads((current / "manifest.json").read_bytes())["bundle"]
        future = self.rewrite_bundle(current, data | {"format": data["format"] + 1})
        self.prune_boundary()
        with self.assertRaisesRegex(SystemExit, "cache"):
            self.prune("--all")
        self.assertTrue(future.is_dir())
        self.assertFalse(self.requests)

    def test_prune_all_never_deletes_corrupt_unsealed_aliased_or_unexpected_files(self):
        self.storage_boundary()
        directory = self.prepared()
        disk = directory / "disk.ext4"
        original = disk.read_bytes()
        self.prune_boundary()
        unknown = directory / "other"
        unknown.write_text("keep")
        with self.assertRaises(SystemExit):
            self.prune("--all")
        self.assertEqual(unknown.read_text(), "keep")
        unknown.unlink()
        alias = self.home / "alias"
        os.link(disk, alias)
        with self.assertRaises(SystemExit):
            self.prune("--all")
        self.assertEqual(alias.read_bytes(), original)
        alias.unlink()
        disk.chmod(0o600)
        with self.assertRaises(SystemExit):
            self.prune("--all")
        disk.write_bytes(b"!" + original[1:])
        disk.chmod(0o400)
        with self.assertRaises(SystemExit):
            self.prune("--all")
        self.assertEqual(disk.read_bytes(), b"!" + original[1:])
        self.assertFalse(self.requests)

    def test_prune_rejects_late_usage_state_replacement_before_any_unlink(self):
        self.storage_boundary()
        directory = self.prepared()
        key = "cache-use-" + directory.name
        confirmed = False

        def approve():
            nonlocal confirmed
            confirmed = True
            return "yes\n"

        def detach(*args, **kwargs):
            if confirmed:
                with state_lock("unrelated") as state:
                    write_state(state, "images", key, {"foreign": True})
            return {"state": "absent"}

        with patch("sbx.runtime.disk._invoke", detach), self.assertRaisesRegex(SystemExit, "cache"):
            self.prune("--all", answer=approve)
        with state_lock("images") as state:
            self.assertEqual(read_state(state, "images", key), {"foreign": True})
        self.assertTrue((directory / "disk.ext4").is_file())

    def test_prune_all_keeps_a_busy_disk_even_if_a_stale_inventory_reports_absence(self):
        self.storage_boundary()
        directory = self.prepared()
        self.prune_boundary()
        with (directory / "disk.ext4").open("rb") as disk:
            fcntl.flock(disk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(SystemExit, "cache"):
                self.prune("--all")
        self.assertTrue(directory.exists())
        self.assertNotIn("[y/N]", self.error.getvalue())

    def test_prune_only_recovers_known_detached_failed_preparations(self):
        self.storage_boundary()
        self.detach = {"state": "running"}
        with self.assertRaises(SystemExit):
            self.prepared()
        staging = self.cache / "staging"
        failed, = staging.iterdir()
        unknown = staging / SEED
        unknown.mkdir(mode=0o700)
        foreign = unknown / "disk.ext4"
        foreign.write_bytes(b"keep")
        foreign.chmod(0o600)
        with self.assertRaisesRegex(SystemExit, "release"):
            self.prune()
        self.assertTrue((failed / "seed.json").exists())
        self.detach = {"state": "absent"}
        self.assertIn("1 failed preparation", self.prune())
        self.assertFalse(failed.exists())
        self.assertEqual(foreign.read_bytes(), b"keep")
        self.assertIn("No", self.prune("--all", terminal=False))
        self.assertEqual(foreign.read_bytes(), b"keep")

    def test_prune_rechecks_staging_pin_and_lock_not_just_an_id_or_private_permissions(self):
        self.storage_boundary()
        self.detach = {"state": "running"}
        with self.assertRaises(SystemExit):
            self.prepared()
        self.detach = {"state": "absent"}
        failed, = (self.cache / "staging").iterdir()
        disk = failed / "disk.ext4"
        info = disk.stat()
        with state_lock(f"disk-{info.st_dev}-{info.st_ino}"), self.assertRaisesRegex(SystemExit, "lock"):
            self.prune("--all")
        marker = failed / "seed.json"
        data = marker.read_bytes()
        for entry in (marker, disk):
            saved = entry.rename(self.home / entry.name)
            entry.symlink_to(saved)
            try:
                with self.assertRaisesRegex(SystemExit, "cache"):
                    self.prune("--all")
            finally:
                entry.unlink()
                saved.rename(entry)
        marker.unlink()
        marker.write_bytes(data.replace(failed.name.encode(), SEED.encode()))
        marker.chmod(0o400)
        with self.assertRaisesRegex(SystemExit, "cache"):
            self.prune()
        self.assertTrue(disk.exists())
        marker.unlink()
        marker.write_bytes(data)
        marker.chmod(0o400)

        def swap():
            disk.rename(self.home / "saved")
            disk.touch(mode=0o600)
            return "yes\n"

        with self.assertRaisesRegex(SystemExit, "cache"):
            self.prune(answer=swap)
        self.assertTrue(marker.is_file() and disk.is_file())
        self.assertEqual((self.home / "saved").stat().st_ino, info.st_ino)

    def test_prune_interrupted_seal_verifies_the_manifest_and_any_remaining_owner_record(self):
        self.storage_boundary()
        with patch("sbx.cache._publish", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.prepared()
        failed, = (self.cache / "staging").iterdir()
        self.prune_boundary()
        self.assertIn("1 failed preparation", self.prune())
        self.assertFalse(failed.exists())
        self.assertGreaterEqual(self.requests.count(failed.name), 2)

    def test_prune_failed_stage_with_both_marker_and_manifest_needs_both_pins(self):
        self.storage_boundary()
        with patch("sbx.cache.os.fchmod", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.prepared()
        failed, = (self.cache / "staging").iterdir()
        manifest = failed / "manifest.json"
        original = manifest.read_bytes()
        manifest.unlink()
        manifest.write_bytes(original[:-1] + b"!")
        manifest.chmod(0o400)
        with self.assertRaisesRegex(SystemExit, "cache"):
            self.prune()
        self.assertTrue((failed / "seed.json").is_file())
        manifest.unlink()
        manifest.write_bytes(original)
        manifest.chmod(0o400)
        self.assertIn("1 failed preparation", self.prune())
        self.assertFalse(failed.exists())

    def test_only_successful_preparation_reuse_and_clone_record_last_use_under_lock(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None

        def now():
            with self.assertRaises(SystemExit), state_lock("prepared", wait=False):
                self.fail("last use must be recorded before releasing the cache lock")
            return timestamp

        with patch("time.time_ns", now):
            timestamp = 10**18
            bundle = prepare_bundle(*args)
            directory = self.cache / "prepared/builtin" / bundle.generation
            entries = {path: path.stat().st_ctime_ns for path in directory.iterdir()}
            key = "cache-use-" + bundle.generation
            self.assertEqual(read_state(self.state, "images", key)["used_ns"], timestamp)
            timestamp += 1
            prepare_bundle(*args)
            self.assertEqual(read_state(self.state, "images", key)["used_ns"], timestamp)
            timestamp += 1
            clone_bundle(self.state, bundle, SANDBOX)
            self.assertEqual(read_state(self.state, "images", key)["used_ns"], timestamp)
            timestamp += 1
            with patch("sbx.cache.provision", side_effect=SystemExit("failed")), self.assertRaises(SystemExit):
                clone_bundle(self.state, bundle, SANDBOX)
            self.assertEqual(read_state(self.state, "images", key)["used_ns"], timestamp - 1)
            self.assertEqual({path: path.stat().st_ctime_ns for path in directory.iterdir()}, entries)

    def test_untrusted_last_use_state_is_not_replaced_or_required_for_preparation(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        bundle, = select_bundles(*args)
        key = "cache-use-" + bundle.generation
        write_state(self.state, "images", key, {"foreign": True})
        with patch("sys.stderr") as error:
            self.assertEqual(prepare_bundle(*args), bundle)
            self.assertTrue(error.write.called)
        self.assertEqual(read_state(self.state, "images", key), {"foreign": True})

    def test_last_use_write_failure_does_not_invalidate_a_verified_disk(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        bundle = prepare_bundle(*args)
        key = "cache-use-" + bundle.generation
        before = read_state(self.state, "images", key)
        with patch("sbx.state.os.replace", side_effect=OSError("out of space")), patch("sys.stderr") as error:
            self.assertEqual(prepare_bundle(*args), bundle)
            self.assertTrue(error.write.called)
        self.assertEqual(read_state(self.state, "images", key), before)

    def test_derived_bundle_clones_builtin_disk_and_imports_only_new_identities(self):
        self.storage_boundary()
        ruby = {"stage": "sbx/ruby:" + "f" * 32,
                "identity": GENERATION["identity"] | {"index": "sha256:" + "e" * 64}}
        record_current(self.state, "ruby", ruby, "3" * 64)
        child = prepare_bundle(CONTAINER, self.state, "ruby", ruby, ruby, None)
        self.assertEqual([call.args[1] for call in self.export.call_args_list], [GENERATION["stage"], ruby["stage"]])
        parent = self.cache / "prepared/builtin" / child.parent
        info = (parent / "disk.ext4").stat()
        source = {"bundle": "builtin/" + child.parent, "disk": {"device": info.st_dev, "inode": info.st_ino}}
        self.assertEqual(self.sources, [None, source])
        alias = GENERATION | {"stage": "sbx/alias:" + "b" * 32}
        record_current(self.state, "alias", alias, "4" * 64)
        prepare_bundle(CONTAINER, self.state, "alias", alias, alias, None)
        self.assertEqual(self.sources, [None, source, source])
        self.assertEqual(self.export.call_count, 2)
        self.assertEqual(len(set(self.placeholders)), 3)

    def test_workspace_bundle_records_source_for_pruning_but_never_mounts_it(self):
        self.storage_boundary()
        project = self.home / "project"
        project.mkdir()
        info = project.stat()
        name = workspace_image_name(project, info.st_dev, info.st_ino)
        pin = GENERATION | {"stage": f"sbx/{name}:" + "f" * 32}
        record_current(self.state, name, pin, "3" * 64)
        args = CONTAINER, self.state, name, pin, pin, None
        bundle = prepare_bundle(*args, workspace=project)
        directory = self.cache / "prepared/workspace" / name / bundle.generation
        manifest = json.loads((directory / "manifest.json").read_bytes())
        self.assertEqual(manifest["bundle"]["workspace"], {
            "path": str(project), "device": info.st_dev, "inode": info.st_ino,
        })
        self.assertNotIn(project, self.placeholders)
        project.rename(self.home / "previous")
        project.mkdir()
        with self.assertRaises(SystemExit):
            prepare_bundle(*args, workspace=project)

    def test_runtime_clone_holds_the_cache_lock_and_rechecks_private_source_before_provision(self):
        self.storage_boundary()
        bundle = prepare_bundle(CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None)
        directory = self.cache / "prepared/builtin" / bundle.generation
        source = directory / "disk.ext4"
        for entry in (self.cache, directory.parent, directory, source, directory / "manifest.json"):
            with self.subTest(entry=entry):
                saved = entry.rename(self.home / "alias")
                entry.symlink_to(saved)
                with self.assertRaises((SystemExit, OSError)):
                    clone_bundle(self.state, bundle, SANDBOX)
                entry.unlink()
                saved.rename(entry)
        os.link(source, self.home / "hardlink")
        with self.assertRaises(SystemExit):
            clone_bundle(self.state, bundle, SANDBOX)
        (self.home / "hardlink").unlink()
        self.assertEqual(self.sources, [None])

        def locked_clone(*args, **kwargs):
            with self.assertRaises(SystemExit), state_lock("prepared", wait=False):
                self.fail("prune could remove an in-flight clone source")
            return self.native(*args, **kwargs)

        with patch("sbx.runtime.disk._invoke", locked_clone):
            disk = clone_bundle(self.state, bundle, SANDBOX)
        self.assertEqual(self.sources[-1]["bundle"], "builtin/" + bundle.generation)
        self.assertNotEqual(disk.inode, source.stat().st_ino)
        self.assertEqual(disk.path.read_bytes(), source.read_bytes())
        self.assertEqual(runtime_disk_ids(self.state), {SANDBOX})

    def test_same_size_corruption_during_clone_is_rejected_before_seeding_a_derived_bundle(self):
        self.storage_boundary()
        pin = GENERATION | {"stage": "sbx/dev:" + "d" * 32}
        record_current(self.state, "dev", pin, "4" * 64)

        def damage_clone(action, sandbox, **fields):
            result = self.native(action, sandbox, **fields)
            if fields.get("source"):
                with (self.cache / "staging" / sandbox / "disk.ext4").open("r+b") as file:
                    file.write(b"corrupt")
            return result

        with patch("sbx.runtime.disk._invoke", damage_clone), self.assertRaises(SystemExit):
            prepare_bundle(CONTAINER, self.state, "dev", pin, pin, None)
        self.assertEqual(len(self.placeholders), 1)
        self.assertFalse(list((self.cache / "prepared/global/dev").iterdir()))

    def test_rejects_dirty_truncated_or_corrupt_ext4_and_never_overwrites_a_bad_hit(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        original = self.native
        for offset, data in ((56, b"xx"), (58, b"\0"), (96, b"\4"), (4, b"\x09")):
            def damaged(action, sandbox, **fields):
                reply = original(action, sandbox, **fields)
                if action == "workspace-detached":
                    with (self.cache / "staging" / sandbox / "disk.ext4").open("r+b") as file:
                        file.seek(1024 + offset)
                        file.write(data)
                return reply

            with self.subTest(offset=offset), patch("sbx.runtime.disk._invoke", damaged), self.assertRaises(SystemExit):
                prepare_bundle(*args)
        good = prepare_bundle(*args)
        directory = self.cache / "prepared/builtin" / good.generation
        for name in ("disk.ext4", "manifest.json"):
            with self.subTest(name=name):
                file = directory / name
                original_bytes = file.read_bytes()
                file.chmod(0o600)
                changed = original_bytes[:-1] + b"!"
                file.write_bytes(changed)
                file.chmod(0o400)
                with self.assertRaises(SystemExit):
                    prepare_bundle(*args)
                self.assertEqual(file.read_bytes(), changed)
                file.chmod(0o600)
                file.write_bytes(original_bytes)
                file.chmod(0o400)

    def test_failure_discards_only_its_own_detached_seed_and_retry_uses_the_same_publication(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        staging = self.cache / "staging"
        self.detach = {"state": "running"}
        with self.assertRaises(SystemExit):
            prepare_bundle(*args)
        unknown, = staging.iterdir()
        self.assertTrue((unknown / "disk.ext4").is_file())
        info = (unknown / "disk.ext4").stat()
        self.assertEqual(json.loads((unknown / "seed.json").read_bytes()), {
            "sandbox": unknown.name, "disk": {"device": info.st_dev, "inode": info.st_ino},
        })
        self.detach = {"state": "absent"}
        with patch.dict(self.replies, {"shutdown": {"state": "error", "error": "invalid workspace request"}}):
            with self.assertRaises(SystemExit):
                prepare_bundle(*args)
        self.assertEqual(list(staging.iterdir()), [unknown])
        self.assertFalse(list((self.cache / "prepared/builtin").iterdir()))
        with patch("sbx.image.selection.build_selected_image") as rebuild:
            result = prepare_bundle(*args)
            rebuild.assert_not_called()
        self.assertEqual(result.images, {"ubuntu": GENERATION})
        self.assertEqual(list(staging.iterdir()), [unknown])

    def test_publish_never_replaces_a_concurrent_directory_or_follows_a_rebound_parent(self):
        self.storage_boundary()
        args = CONTAINER, self.state, "ubuntu", GENERATION, GENERATION, None
        bundle, = select_bundles(*args)
        scope = self.cache / "prepared/builtin"
        target = scope / bundle.generation
        for conflict in ("occupied", "redirected"):
            def interfere(action, sandbox, **fields):
                if action == "workspace-detached":
                    self.assertFalse(target.exists())
                    with self.assertRaises(SystemExit), state_lock("prepared", wait=False):
                        self.fail("cache not locked through detach")
                    if conflict == "occupied":
                        target.mkdir(mode=0o700)
                    else:
                        moved = scope.rename(self.home / "moved")
                        scope.symlink_to(moved)
                return self.native(action, sandbox, **fields)

            with self.subTest(conflict=conflict), patch("sbx.runtime.disk._invoke", interfere):
                with self.assertRaises((SystemExit, OSError)):
                    prepare_bundle(*args)
                if conflict == "occupied":
                    self.assertEqual(list(target.iterdir()), [])
                    target.rmdir()
                else:
                    self.assertFalse(target.exists())

    def test_dedicated_vm_only_prepares_new_images_and_confirms_shutdown_before_deletion(self):
        events = self.seed_boundary()
        seed = Disk(SEED, **self.make_seed())
        _seed(CONTAINER, seed, GENERATION, [GENERATION])
        self.assertEqual(events, ["create", "start", "install", "bootstrap", "prepare-image", "inventory",
                                  "shutdown", "stop", "delete"])
        self.assertTrue(self.requests[0]["seed"])
        self.assertEqual(self.export.call_args.args[1:], (GENERATION["stage"], GENERATION["identity"]))
        self.assertFalse(self.placeholders[0].exists())

    def test_unexpected_vm_loss_and_replaced_placeholder_do_not_authorize_publication_or_deletion(self):
        self.seed_boundary()
        seed = Disk(SEED, **self.make_seed())

        def disappear(vm, operation):
            self.running = None
            return {"state": "stopped"}

        with self.subTest("missing VM"), patch.object(Workspace, "shutdown", disappear), self.assertRaises(SystemExit):
            _seed(CONTAINER, seed, GENERATION, [])

        def replace_settings(vm, operation):
            settings = vm.instance.workspace / ".sbx"
            settings.rename(vm.instance.workspace / "previous")
            settings.mkdir(mode=0o700)
            return {"state": "stopped"}

        with patch.object(Workspace, "shutdown", replace_settings), self.assertRaises((SystemExit, OSError)):
            _seed(CONTAINER, seed, GENERATION, [])
        workspace = self.placeholders[-1]
        try:
            self.assertTrue((workspace / ".sbx").exists())
        finally:
            for entry in workspace.iterdir():
                entry.rmdir()
            workspace.rmdir()

    def test_nonempty_inventory_and_error_receipts_abort_preparation_and_tear_down_the_vm(self):
        events = self.seed_boundary()
        seed = Disk(SEED, **self.make_seed())
        identity = GENERATION["identity"]
        slot = {"slot": "f" * 32, "parent": identity["layers"][0], "identity": identity}
        dirty = {"state": "ready", "containers": [], "slots": [slot]}
        error = {"state": "error", "error": "invalid workspace request"}
        for action, reply in (("inventory", dirty), ("bootstrap", error), ("prepare-image", error), ("shutdown", error)):
            with self.subTest(action=action), patch.dict(self.replies, {action: reply}):
                events.clear()
                with self.assertRaises(SystemExit):
                    _seed(CONTAINER, seed, GENERATION, [GENERATION])
                self.assertEqual(events[-3:], [action, "stop", "delete"])
                self.assertFalse(self.placeholders[-1].exists())

    def test_seed_bootstrap_has_no_grants_and_is_never_sent_to_runtime_storage(self):
        seed = Disk(SEED, **self.make_seed())
        operation = "e" * 32
        with patch.object(Workspace, "_root") as upload, patch.object(Workspace, "_require_running"), \
                patch.object(Workspace, "_native", side_effect=[{"state": "completed"}, {"state": "ready"}]):
            for disk, instance in ((Disk(SANDBOX, 1, 2), INSTANCE), (seed, replace(INSTANCE, forward_agent=True))):
                with self.assertRaises(SystemExit):
                    Workspace(CONTAINER, disk, instance).bootstrap_seed(operation)
            upload.assert_not_called()
            self.assertEqual(Workspace(CONTAINER, seed, INSTANCE).bootstrap_seed(operation), {"state": "ready"})
            self.assertEqual(json.loads(upload.call_args.kwargs["input"]), {
                "action": "bootstrap", "generation": INSTANCE.name[6:], "seed": True, "mounts": [], "ssh": False,
            })

    def test_prepare_image_binds_the_export_and_receipt_to_the_pin_and_unpacked_chain(self):
        vm = Workspace(CONTAINER, Disk(SEED, **self.make_seed()), INSTANCE)
        identity = GENERATION["identity"]
        operation = "d" * 32
        receipt = {"state": "prepared", "identity": identity, "parent": identity["layers"][0]}
        with patch.object(Workspace, "_root") as upload, patch.object(Workspace, "_require_running"), \
                patch.object(Workspace, "_native", side_effect=[{"state": "completed"}, receipt]), \
                patch.object(Workspace, "_transfer_image") as export:
            with self.assertRaises(SystemExit):
                vm.prepare_image(operation, GENERATION | {"stage": "sbx/ubuntu:latest"})
            export.assert_not_called()
            self.assertEqual(vm.prepare_image(operation, GENERATION), receipt)
            export.assert_called_once_with(operation, GENERATION["stage"], identity)
            self.assertEqual(json.loads(upload.call_args.kwargs["input"]), {
                "action": "prepare-image", "generation": INSTANCE.name[6:], "identity": identity,
            })
        for change in ({"identity": identity | {"command": ["other"]}}, {"parent": identity["manifest"]},
                       {"extra": None}, {"state": "ready"}):
            with self.subTest(change=change), patch.object(Workspace, "_native", return_value=receipt | change), \
                    self.assertRaises(SystemExit):
                vm.observe(operation, "prepare-image", identity=identity)

    def test_provision_passes_prepared_source_and_expected_inode_to_native_helper(self):
        source = {"bundle": "builtin/" + "e" * 64, "disk": {"device": 1, "inode": 2}}
        with patch("sbx.runtime.disk._invoke", return_value=self.make_seed()) as invoke:
            disk = provision(SEED, GENERATION, source=source)
        invoke.assert_called_once_with("workspace-provision", SEED, generation=GENERATION, source=source)
        self.assertEqual(disk.path, self.path)

    def test_seed_is_private_and_never_listed_as_a_runtime_orphan(self):
        with patch("sbx.runtime.disk._invoke", return_value=self.make_seed()):
            disk = provision(SEED, GENERATION)
        self.assertEqual(disk.path, self.path)
        self.assertEqual(runtime_disk_ids(self.state), set())
        with disk.open_file() as fd:
            self.assertTrue(os.path.samestat(os.fstat(fd), self.path.stat()))
        for parent in (self.cache, self.cache / "staging", self.path.parent):
            moved = parent.rename(self.home / "alias")
            parent.symlink_to(moved)
            with self.assertRaises(SystemExit):
                disk.verify_file()
            parent.unlink()
            moved.rename(parent)
