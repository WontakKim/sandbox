import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount
from sbx.workspace.shares import capture_shares, validate_share_settings
from fixtures import simulate_owner


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.workspace = root / "Users/example/workspace/Back_end.api-2"
        self.workspace.mkdir(parents=True)
        prefix = "".join(c if c.isalnum() else "-" for c in str(root))
        self.bucket = self.home / ".claude/projects" / f"{prefix}-Users-example-workspace-Back-end-api-2"

    def capture(self, workspace=None, command="claude"):
        return capture_shares({"claude": {"sessions": True}}, [command], workspace or self.workspace, use_config=True)

    def test_only_the_current_project_is_shared_in_place(self):
        self.bucket.mkdir(parents=True)
        session = "52b74abc-2cbb-4cf4-b774-e0f69a51dd0a"
        transcript = self.bucket / f"{session}.jsonl"
        record = {"cwd": str(self.workspace), "sessionId": session, "claude": {"settings": True}}
        history = (json.dumps(record) + '\r\n{"cwd":"/workspace"}\n').encode()
        transcript.write_bytes(history)
        for name in ("sessions", "file-history", "projects/-other"):
            (self.home / ".claude" / name).mkdir()
        for name in ("history.jsonl", ".credentials.json", "settings.json"):
            (self.home / ".claude" / name).touch()
        expected = BindMount(str(self.bucket), "/home/sandbox/.claude/projects/-workspace", "transcripts")
        self.assertEqual(self.capture(command="/opt/bin/claude").mounts, (expected,))
        self.assertEqual(list(self.bucket.iterdir()), [transcript])
        self.assertEqual(transcript.read_bytes(), history)
        self.assertEqual(capture_shares({}, ["claude"], self.workspace, use_config=True).mounts, ())

    def test_first_launch_creates_an_empty_private_bucket_and_recapture_tracks_its_root(self):
        os.umask(0)
        first = self.capture()
        os.umask(0o077)
        binding, = self.home.glob(".sbx/state/workspaces/transcripts*.json")
        self.assertEqual(json.loads(binding.read_text())["workspace"], str(self.workspace))
        self.assertEqual(first.mounts[0].source, str(self.bucket))
        for path in (self.bucket, self.bucket.parent, self.home / ".claude"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        self.assertEqual(list(self.bucket.iterdir()), [])
        (self.bucket / "new.jsonl").write_bytes(b'{"cwd":"/workspace"}\n')
        self.assertEqual(self.capture(), first)
        self.bucket.rename(self.home / "old")
        self.bucket.mkdir(mode=0o700)
        self.assertNotEqual(self.capture(), first)

    def test_unsafe_parents_must_not_redirect_creation_or_grant_the_workspace(self):
        target = self.home / "outside"
        target.mkdir()
        for path in (self.home / ".claude", self.bucket.parent, self.bucket):
            path.symlink_to(target)
            with self.subTest(link=path), self.assertRaises(ValueError):
                self.capture()
            self.assertEqual(list(target.iterdir()), [])
            path.unlink()
            path.mkdir()
            with self.subTest(owner=path), simulate_owner(path, os.getuid() + 1), self.assertRaises(ValueError):
                self.capture()
            path.chmod(0o770)
            with self.subTest(writable=path), self.assertRaises(ValueError):
                self.capture()
            path.chmod(0o700)
            self.assertEqual(list(path.iterdir()), [])
        for workspace in (self.home, self.home / ".claude", self.bucket.parent):
            with self.subTest(overlap=workspace), self.assertRaisesRegex(ValueError, "workspace"):
                self.capture(workspace)

    def test_rechecks_links_inside_the_bucket_and_ignores_unselected_buckets(self):
        self.bucket.mkdir(parents=True)
        private = self.home / "secret"
        private.write_text("not history")
        (self.bucket.parent / "-other").symlink_to(private)
        self.capture()
        link = self.bucket / "history.jsonl"
        for create in (link.symlink_to, link.hardlink_to):
            create(private)
            with self.subTest(link=create), self.assertRaises(ValueError):
                self.capture()
            link.unlink()
        (self.bucket / "nested").mkdir()
        (self.bucket / "nested/alias").symlink_to(self.workspace)
        with self.assertRaises(ValueError):
            self.capture()

    def test_requires_a_writable_project_directory_even_on_recapture(self):
        self.bucket.mkdir(parents=True)
        self.capture()
        self.bucket.chmod(0o500)
        with self.assertRaises(ValueError):
            self.capture()

    def test_only_verified_canonical_workspace_keys_are_supported(self):
        root = self.home.parent
        limit = root / ("x" * (199 - len(str(root))))
        limit.mkdir()
        alias = root / "alias"
        alias.symlink_to(self.workspace)
        for name in (limit.name + "x", "caf\u00e9", "a\nb"):
            (root / name).mkdir()
        for path in (root / (limit.name + "x"), root / "caf\u00e9", root / "a\nb", alias):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "claude.sessions"):
                self.capture(path)
        self.assertFalse((self.home / ".claude").exists())
        self.assertEqual(len(Path(self.capture(limit).mounts[0].source).name), 200)

    def test_cannot_create_history_or_bindings_through_an_aliased_parent(self):
        for name in (".Sbx", ".Claude"):
            other = self.home / name
            other.mkdir()
            canonical = self.home / name.lower()
            if canonical.exists() and other.samefile(canonical):
                with self.assertRaisesRegex(ValueError, "claude.sessions"):
                    self.capture()
            else:
                self.capture()
            self.assertEqual(list(other.iterdir()), [])
            other.rmdir()

    def test_case_alias_of_an_existing_bucket_cannot_claim_an_unbound_project(self):
        alias = self.bucket.with_name(self.bucket.name.swapcase())
        alias.mkdir(parents=True)
        if self.bucket.exists():
            with self.assertRaisesRegex(ValueError, "claude.sessions"):
                self.capture()
        else:
            self.assertEqual(self.capture().mounts[0].source, str(self.bucket))

    def test_conflicting_cwd_in_existing_or_new_history_stops_capture_without_echoing_data(self):
        self.bucket.mkdir(parents=True)
        transcript = self.bucket / "existing.jsonl"
        history = b'{"type":"file-history-snapshot"}\n{"cwd":"/workspace"}\n{"cwd":"/private-marker"}\n'
        for phase in ("initial", "reuse"):
            transcript.write_bytes(history)
            with self.subTest(phase=phase):
                with self.assertRaisesRegex(ValueError, "claude.sessions") as error:
                    self.capture()
                self.assertNotIn("private-marker", str(error.exception))
            self.assertEqual(transcript.read_bytes(), history)
            transcript.unlink()
            self.capture()

    def test_an_empty_or_guest_only_bucket_cannot_be_claimed_by_a_second_workspace(self):
        first = self.capture()
        for name in ("workspace-Back-end-api-2", "workspace.back-end-api-2"):
            other = self.workspace.parents[1] / name
            other.mkdir()
            with self.subTest(collision=name), self.assertRaisesRegex(ValueError, "claude.sessions"):
                self.capture(other)
            (self.bucket / "guest.jsonl").write_bytes(b'{"cwd":"/workspace"}\n')
        self.assertEqual(self.capture(), first)
        distinct = self.workspace.parent / "frontend"
        distinct.mkdir()
        self.assertNotEqual(self.capture(distinct).mounts[0].source, str(self.bucket))
        self.bucket.rename(self.home / "old")
        with self.assertRaisesRegex(ValueError, "claude.sessions"):
            self.capture(self.workspace.parents[1] / "workspace-Back-end-api-2")
        self.assertFalse(self.bucket.exists())

    def test_cannot_keep_the_binding_inside_the_writable_workspace(self):
        state = self.home / ".sbx/state"
        state.mkdir(parents=True)
        for workspace in (state.parent, state):
            with self.subTest(workspace=workspace), self.assertRaisesRegex(ValueError, "workspace"):
                self.capture(workspace)
        self.assertEqual(list(state.iterdir()), [])

    def test_sessions_is_a_claude_only_boolean(self):
        for value in (True, False):
            validate_share_settings({"claude": {"sessions": value}})
        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "claude.sessions"):
                validate_share_settings({"claude": {"sessions": value}})
        with self.assertRaises(ValueError):
            validate_share_settings({"codex": {"sessions": True}})

    def test_inactive_sharing_does_not_create_or_grant_anything(self):
        enabled = {"claude": {"sessions": True}}
        for defaults, command, use_config in (
            ({}, ["claude"], True), ({"claude": {"sessions": False}}, ["claude"], True),
            (enabled, ["claude"], False), (enabled, ["codex", "claude"], True), (enabled, ["claude-dev"], True),
        ):
            with self.subTest(defaults=defaults, command=command):
                shares = capture_shares(defaults, command, self.workspace, use_config=use_config)
                self.assertEqual(shares.mounts, ())
                self.assertEqual(list(self.home.iterdir()), [])
