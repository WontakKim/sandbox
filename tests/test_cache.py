from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.cache import _seed, clone_bundle, prepare_bundle, select_bundles
from sbx.host_cas import HostCAs
from sbx.image.definitions import workspace_image_name
from sbx.image.generations import record_current
from sbx.image.trust import variant_key
from sbx.runtime.disk import Disk, runtime_disk_ids
from sbx.runtime.workspace import Workspace, provision
from sbx.state import state_lock, write_state
from test_disk import CONTAINER, GENERATION, INSTANCE, SANDBOX


SEED = "sbx-s-" + "c" * 32


class CacheCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.state = self.enterContext(state_lock("images"))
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
