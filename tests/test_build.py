import argparse
from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sbx


UBUNTU = "sbx/ubuntu:latest"
RECIPES = Path(sbx.__file__).parent / "images"


def image(reference, number=1):
    # Apple Container 1.8 returns an OCI index and a separate manifest per platform.
    index = f"{number:064x}"
    platform = {"architecture": "arm64", "os": "linux"}
    return {
        "configuration": {"name": "docker.io/" + reference, "descriptor": {"digest": "sha256:" + index}},
        "id": index,
        "variants": [{
            "platform": platform,
            "digest": f"sha256:{number + 100:064x}",
            "config": {
                **platform,
                "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "a" * 64, f"sha256:{number + 200:064x}"]},
                "config": {"User": "sandbox", "Env": ["PATH=/usr/bin", "HOME=/home/sandbox"], "Cmd": ["/bin/bash"]},
            },
        }],
    }


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.home / ".sandbox/state"
        (self.home / "kernels").mkdir()
        (self.home / "kernels/default.kernel-arm64").touch()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch("shutil.which", return_value="/fake/container"))
        self.enterContext(patch("signal.signal"))
        self.enterContext(patch("subprocess.run", side_effect=self.container))
        self.calls = []
        self.builds = []
        self.build_status = 0
        self.tags = []
        self.images = {}
        self.reserved_stages = False
        self.inspect_result = None
        self.on_build = lambda stage: None
        self.on_tag = lambda source, target: None

    def container(self, command, **options):
        executable, *args = command
        self.assertEqual(str(executable), "/fake/container")
        self.calls.append(args)
        if args == ["system", "status", "--format", "json"]:
            result = {"status": "running", "paths": {"appRoot": str(self.home)}}
            return subprocess.CompletedProcess(command, 0, json.dumps(result).encode())
        if args == ["image", "list", "--format", "json"]:
            return subprocess.CompletedProcess(command, 0, json.dumps(list(self.images.values())).encode())
        if args[:2] == ["image", "inspect"]:
            ref = args[2]
            if ref == UBUNTU and self.inspect_result is not None:
                return subprocess.CompletedProcess(command, *self.inspect_result)
            if self.reserved_stages and not ref.endswith(":latest"):
                self.images[ref] = image(ref)
            if ref not in self.images:
                return subprocess.CompletedProcess(command, 1, b"", f"Error: image not found: {ref}\n".encode())
            return subprocess.CompletedProcess(command, 0, json.dumps([self.images[ref]]).encode())
        if args[0] == "build":
            self.assertNotIn("--pull", args)
            self.assertNotIn("--push", args)
            self.assertEqual(args[args.index("--platform") + 1], "linux/arm64")
            self.assertIsNone(options.get("stdout"))
            self.assertIsNone(options.get("stderr"))
            cwd = Path(options.get("cwd") or ".")
            context = (cwd / args[-1]).resolve()
            staged = context / "Containerfile"
            self.assertEqual(list(context.iterdir()), [staged])
            parser = argparse.ArgumentParser(allow_abbrev=False)
            parser.add_argument("-f", "--file", type=Path, default=staged)
            build, _ = parser.parse_known_args(map(os.fspath, args[1:-1]))
            recipe = cwd / build.file
            self.assertEqual(recipe.resolve(), staged)
            self.assertEqual(stat.S_IMODE(context.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(recipe.stat().st_mode), 0o600)
            stage = args[args.index("--tag") + 1]
            self.builds.append((stage, recipe.read_bytes()))
            if self.build_status:
                return subprocess.CompletedProcess(command, self.build_status)
            self.images[stage] = image(stage, len(self.builds))
            for agent in ("claude", "codex"):
                if recipe.read_bytes() == (RECIPES / agent / "Containerfile").read_bytes():
                    parent = self.images[UBUNTU]["variants"][0]["config"]
                    child = self.images[stage]["variants"][0]["config"]
                    child["rootfs"]["diff_ids"] = parent["rootfs"]["diff_ids"] + ["sha256:" + "e" * 64]
                    child["config"]["Cmd"] = [agent]
            self.on_build(stage)
        elif args[:2] == ["image", "tag"]:
            source, target = args[2:]
            self.tags.append((source, target))
            status = self.on_tag(source, target)
            if status:
                return subprocess.CompletedProcess(command, status)
            self.tag(source, target)
        else:
            self.fail(args)
        return subprocess.CompletedProcess(command, 0)

    def tag(self, source, target):
        row = json.loads(json.dumps(self.images[source]))
        row["configuration"]["name"] = "docker.io/" + target
        self.images[target] = row

    def build(self, *args):
        with patch("sys.argv", ["sbx", "build", *args]):
            return sbx.main()

    def test_help_includes_build_alongside_inventory_commands(self):
        with patch("sys.argv", ["sbx", "--help"]), redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            sbx.main()
        for verb in ("images", "profiles", "build"):
            self.assertIn(f"sbx {verb}", output.getvalue())
        self.assertEqual(self.calls, [])

    def test_packaged_inputs_are_validated_before_runtime_setup(self):
        recipe = self.home / "claude/Containerfile"
        recipe.parent.mkdir()
        for data in ("FROM $BASE", "FROM sbx/codex:latest", "FROM sbx/ubuntu:latest\nCOPY extra /extra"):
            recipe.write_text(data)
            (recipe.parent / "extra").touch()
            with self.subTest(data=data), patch("sbx.definitions.PACKAGED", self.home), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.build("claude")
        self.assertEqual(self.calls, [])

    def test_build_uses_the_validated_bytes_after_runtime_setup(self):
        recipe = self.home / "ubuntu/Containerfile"
        recipe.parent.mkdir()
        original = (RECIPES / "ubuntu/Containerfile").read_bytes() + b"\n# captured\n"
        recipe.write_bytes(original)

        def replace_input(command, **options):
            if command[1] == "system":
                recipe.write_bytes(b"FROM $CHANGED")
            return self.container(command, **options)

        with patch("sbx.definitions.PACKAGED", self.home), patch("subprocess.run", side_effect=replace_input):
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.builds[0][1], original)

    def test_invalid_build_requests_do_not_prepare_runtime(self):
        for args in ((), ("../ubuntu",), ("other",), ("ubuntu", "."), ("ubuntu", "--no"),
                     ("ubuntu", "-p", "work"), ("ubuntu", "--profile", "work")):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.build(*args)
        self.assertEqual(self.calls, [])

    def test_unowned_latest_is_not_a_build_target(self):
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_occupied_stage_is_not_overwritten(self):
        self.reserved_stages = True
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_requires_definitive_absence_in_both_inspect_and_list(self):
        missing = f"Error: image not found: {UBUNTU}\n".encode()
        for response in [(1, b"", b"offline"), (2, b"", missing), (0, b"[null]", b""), (0, b"?", b"")]:
            self.inspect_result = response
            with self.subTest(response=response), self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build("ubuntu")
        self.inspect_result = (1, b"", missing)
        self.images[UBUNTU] = image(UBUNTU)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.builds, [])
        self.assertEqual(self.tags, [])

    def test_only_verified_linux_arm64_sandbox_outputs_can_be_published(self):
        def corrupt(stage):
            row = self.images[stage]
            variant = row["variants"][0]
            config = variant["config"]
            {"image": row, "variant": variant, "config": config, "startup": config["config"]}[section].update(fields)

        self.on_build = corrupt
        for section, fields in [
            ("image", {"id": "b" * 64}),
            ("image", {"variants": []}),
            ("variant", {"digest": "sha256:abc"}),
            ("variant", {"platform": {"os": "linux", "architecture": "amd64"}}),
            ("config", {"os": "windows"}),
            ("config", {"rootfs": {"diff_ids": []}}),
            ("config", {"rootfs": {"type": "bogus", "diff_ids": ["sha256:" + "a" * 64]}}),
            ("startup", {"User": "root"}),
            ("startup", {"Env": {"HOME=/home/sandbox": ""}}),
            ("startup", {"Env": ["HOME=/home/sandbox", "HOME=/root"]}),
            ("startup", {"Entrypoint": ["sh", "-c"]}),
            ("startup", {"Cmd": "/bin/bash"}),
            ("startup", {"Cmd": ["/bin/bash", "-c", "id"]}),
        ]:
            self.images.clear()
            with self.subTest(fields=fields), self.assertRaisesRegex(SystemExit, "sbx/"):
                self.build("ubuntu")
        self.assertEqual(self.tags, [])

    def test_one_image_lock_excludes_competitors_after_startup(self):
        def check_locks(command, **options):
            if command[1] != "system":
                with (self.state / "startup.lock").open() as startup:
                    fcntl.flock(startup, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locks = [p for p in self.state.glob("*.lock") if p.name != "startup.lock"]
                self.assertEqual(len(locks), 1)
                with locks[0].open() as competitor, self.assertRaises(BlockingIOError):
                    fcntl.flock(competitor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=check_locks):
            self.assertEqual(self.build("ubuntu"), 0)

    def test_tag_requires_private_durable_intent_before_mutation(self):
        events = []
        fsync, replace = os.fsync, os.replace

        def sync(fd):
            events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            fsync(fd)

        def rename(*args, **kwargs):
            events.append("replace")
            replace(*args, **kwargs)

        def check_intent(stage, target):
            self.assertEqual(events[-3:], ["file", "replace", "directory"])
            records = [p for p in self.state.iterdir() if p.is_file() and p.suffix != ".lock"]
            data = "".join(p.read_text() for p in records)
            for path in records:
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            for reference in (stage, target):
                if reference in self.images:
                    row = self.images[reference]
                    self.assertIn(row["configuration"]["descriptor"]["digest"], data)
                    self.assertIn(row["variants"][0]["digest"], data)
            self.assertIn(stage, data)

        self.on_tag = check_intent
        with patch("os.fsync", sync), patch("os.replace", rename):
            self.assertEqual(self.build("ubuntu"), 0)
            self.assertEqual(self.build("--no-profile", "ubuntu"), 0)
        with patch("os.fsync", side_effect=OSError("disk error")), self.assertRaisesRegex(SystemExit, "disk error"):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 2)

    def test_refresh_requires_both_original_tags_and_digests(self):
        self.assertEqual(self.build("ubuntu"), 0)
        stage, = [source for source, _ in self.tags]
        original = json.dumps(self.images)
        for ref in (UBUNTU, stage):
            for change in ("missing", "index", "manifest"):
                self.images = json.loads(original)
                if change == "missing":
                    del self.images[ref]
                elif change == "index":
                    row = self.images[ref]
                    row["id"] = "c" * 64
                    row["configuration"]["descriptor"]["digest"] = "sha256:" + row["id"]
                else:
                    self.images[ref]["variants"][0]["digest"] = "sha256:" + "d" * 64
                with self.subTest(reference=ref, change=change), self.assertRaisesRegex(SystemExit, "sbx/"):
                    self.build("ubuntu")
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.tags, [(stage, UBUNTU)])

    def test_unsafe_ownership_record_cannot_authorize_replacement(self):
        self.assertEqual(self.build("ubuntu"), 0)
        record, = self.state.glob("*.json")
        record.chmod(0o644)
        with self.assertRaisesRegex(SystemExit, "0600"):
            self.build("ubuntu")
        record.chmod(0o600)
        record.write_text("{")
        with self.assertRaisesRegex(SystemExit, "invalid"):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_directory_instead_of_ownership_record_does_not_leak_handles(self):
        self.assertEqual(self.build("ubuntu"), 0)
        record, = self.state.glob("*.json")
        record.unlink()
        record.mkdir()
        before = set(os.listdir("/dev/fd"))
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.assertEqual(set(os.listdir("/dev/fd")), before)
        self.assertEqual(len(self.tags), 1)

    def test_unowned_latest_appearing_during_build_cannot_be_replaced(self):
        foreign = image(UBUNTU, 99)
        self.on_build = lambda stage: self.images.update({UBUNTU: foreign})
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(self.images[UBUNTU], foreign)
        self.assertEqual(self.tags, [])

    def test_interrupted_refresh_blocks_writers_until_exact_candidate_appears(self):
        def interrupt(source, target):
            raise SystemExit(143)

        self.assertEqual(self.build("ubuntu"), 0)
        previous = self.images[UBUNTU]
        self.on_tag = interrupt
        with self.assertRaisesRegex(SystemExit, "143"):
            self.build("ubuntu")
        (old, _), (candidate, _) = self.tags
        self.assertNotEqual(old, candidate)
        self.assertEqual(self.images[UBUNTU], previous)
        self.on_tag = lambda source, target: None
        for observed in (previous, image(UBUNTU, 99), None):
            if observed:
                self.images[UBUNTU] = observed
            else:
                del self.images[UBUNTU]
            with self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(len(self.tags), 2)
        self.tag(candidate, UBUNTU)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(len(self.tags), 3)
        self.assertEqual(self.images[old]["id"], previous["id"])
        self.assertNotEqual(self.images[UBUNTU]["id"], self.images[candidate]["id"])

    def test_failed_tag_cannot_be_retried_blindly(self):
        self.on_tag = lambda source, target: 19
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 19)
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_successful_tag_must_publish_exact_verified_manifest(self):
        def change_manifest(source, target):
            self.images[source]["variants"][0]["digest"] = "sha256:" + "b" * 64

        self.on_tag = change_manifest
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.tags), 1)

    def test_cache_hit_keeps_verified_generation_without_retagging(self):
        self.assertEqual(self.build("ubuntu"), 0)
        original, _ = self.tags[0]
        self.on_build = lambda stage: self.tag(original, stage)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertNotEqual(self.builds[-1][0], original)
        self.assertEqual(self.tags, [(original, UBUNTU)])

    def test_indistinguishable_pending_tag_is_not_proof_of_completion(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_tag = lambda source, target: 1
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        path, = self.state.glob("*.json")
        pending = json.loads(path.read_bytes())
        self.tag(UBUNTU, pending["candidate"]["stage"])
        pending["candidate"]["identity"] = pending["previous"]["identity"]
        path.write_text(json.dumps(pending))
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)

    def test_builds_missing_ubuntu_once_before_packaged_agents(self):
        for name in ("claude", "codex", "claude"):
            self.assertEqual(self.build(name), 0)
        names = ["ubuntu", "claude", "codex", "claude"]
        self.assertEqual([target for _, target in self.tags], [f"sbx/{name}:latest" for name in names])
        self.assertEqual([data for _, data in self.builds], [(RECIPES / name / "Containerfile").read_bytes() for name in names])

    def test_changed_parent_prevents_child_publication_and_future_consumption(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_build = lambda stage: self.images.update({UBUNTU: image(UBUNTU, 99)})
        for name in ("claude", "codex"):
            with self.assertRaisesRegex(SystemExit, UBUNTU):
                self.build(name)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(len(self.tags), 1)

    def test_child_must_inherit_the_ordered_parent_layers(self):
        def reorder_layers(stage):
            layers = self.images[stage]["variants"][0]["config"]["rootfs"]["diff_ids"]
            layers[0], layers[1] = layers[1], layers[0]

        self.assertEqual(self.build("ubuntu"), 0)
        self.on_build = reorder_layers
        with self.assertRaisesRegex(SystemExit, "parent"):
            self.build("codex")
        self.assertEqual(len(self.tags), 1)

    def test_signalled_apple_clients_preserve_signal_status(self):
        self.inspect_result = (-2, b"", b"")
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 130)
        self.inspect_result = None
        self.build_status = -9
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 137)
        self.build_status = 0
        self.on_tag = lambda source, target: -15
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 143)

    def test_interrupted_child_pins_parent_until_complete_but_is_never_published(self):
        delayed = {}

        def interrupt(stage):
            delayed[stage] = self.images.pop(stage)
            raise SystemExit(143)

        self.assertEqual(self.build("ubuntu"), 0)
        self.on_build = interrupt
        with self.assertRaisesRegex(SystemExit, "143"):
            self.build("claude")
        self.on_build = lambda stage: None
        with self.assertRaisesRegex(SystemExit, "claude"):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)
        self.images.update(delayed)
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, UBUNTU])

    def test_completed_child_failure_does_not_block_parent_refresh(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.build_status = 1
        with self.assertRaisesRegex(SystemExit, "1"):
            self.build("codex")
        self.build_status = 0
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, UBUNTU])

    def test_corrupt_previous_generation_cannot_clear_an_ambiguous_publication(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.on_tag = lambda source, target: 1
        with self.assertRaises(SystemExit):
            self.build("ubuntu")
        self.tag(*self.tags[-1])
        path, = self.state.glob("*.json")
        pending = json.loads(path.read_bytes())
        pending["previous"] = {}
        path.write_text(json.dumps(pending))
        with self.assertRaisesRegex(SystemExit, UBUNTU):
            self.build("ubuntu")
        self.assertEqual(len(self.builds), 2)

    def test_failed_build_never_tags(self):
        self.build_status = 17
        with self.assertRaises(SystemExit) as failure:
            self.build("ubuntu")
        self.assertEqual(failure.exception.code, 17)
        self.assertEqual(self.tags, [])

    def test_explicit_no_profile_builds_the_ordinary_image(self):
        self.assertEqual(self.build("ubuntu", "--no-profile"), 0)
        self.assertEqual([target for _, target in self.tags], [UBUNTU])

    def test_builds_packaged_ubuntu_and_tags_locally(self):
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.calls[0][0], "system")
        (stage, recipe), = self.builds
        self.assertNotEqual(stage, UBUNTU)
        expected = Path(sbx.__file__).parent / "images/ubuntu/Containerfile"
        self.assertEqual(recipe, expected.read_bytes())
        self.assertEqual(self.tags, [(stage, UBUNTU)])
