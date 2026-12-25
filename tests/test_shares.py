import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from sbx.runtime.container import BindMount, Instance
from sbx.session.shares import capture_shares, validate_share_settings
from fixtures import simulate_owner


class ShareSettingsTests(unittest.TestCase):
    def test_closed_sections_and_boolean_fields(self):
        for invalid in (None, [], True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_share_settings(invalid)
        validate_share_settings({"default_image": "ubuntu", "ssh": {}, "claude": {}, "codex": {}})
        for section, fields in {
            "ssh": ("known_hosts", "forward_agent"),
            "claude": ("instructions", "rules", "agents", "settings"),
            "codex": ("instructions",),
        }.items():
            for value in (True, None, [], "false", {"other": False}):
                with self.subTest(section=section, value=value), self.assertRaisesRegex(ValueError, section):
                    validate_share_settings({section: value})
            for key in fields:
                for value in (True, False):
                    validate_share_settings({section: {key: value}})
                for value in (1, 0, "true", None, [], {}):
                    with self.subTest(section=section, key=key, value=value), self.assertRaisesRegex(ValueError, section):
                        validate_share_settings({section: {key: value}})
        for section, key in (("ssh", "skills"), ("claude", "known_hosts"), ("codex", "settings")):
            with self.subTest(section=section, key=key), self.assertRaisesRegex(ValueError, section):
                validate_share_settings({section: {key: True}})

    def test_skills_are_unique_direct_names_or_a_single_wildcard(self):
        for section in ("claude", "codex"):
            for value in (None, False, "*", {}, [1], [[]], ["a", "a"], ["A", "a"], ["*", "a"], ["*", "*"],
                          [""], ["."], [".."], ["/x"], ["a/b"], ["a\\b"], ["x:rw"], [",source=x"], ["x\n"], ["x*"]):
                with self.subTest(section=section, value=value), self.assertRaisesRegex(ValueError, "skills"):
                    validate_share_settings({section: {"skills": value}})
            for value in ([], ["*"], ["review", "feature-dev", "A_b.2"]):
                with self.subTest(section=section, value=value):
                    validate_share_settings({section: {"skills": value}})


class ShareTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.home.mkdir()
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), SSH_AUTH_SOCK=str(root / "missing")))

    def create_file(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def mount(self, relative, kind="file"):
        return BindMount(str(self.home / relative), f"/home/sandbox/{relative}", kind)

    def capture(self, command="/bin/bash", **defaults):
        return capture_shares(defaults, [command], self.workspace, use_config=True)

    def listen(self, path):
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(path))
        listener.listen(8)
        listener.settimeout(1)
        return listener

    def test_agent_requires_opt_in_and_a_live_socket_without_protocol_data(self):
        path = self.home / "agent"
        listener = self.listen(path)
        os.environ["SSH_AUTH_SOCK"] = str(path)
        self.assertFalse(self.capture().forward_agent)
        self.assertFalse(self.capture(ssh={"forward_agent": False}).forward_agent)
        shares = self.capture(ssh={"forward_agent": True})
        self.assertTrue(shares.forward_agent)
        self.assertEqual(shares.mounts, ())
        with listener.accept()[0] as connection:
            connection.settimeout(1)
            self.assertEqual(connection.recv(1), b"")
        listener.setblocking(False)
        with self.assertRaises(BlockingIOError):
            listener.accept()

    def test_missing_stale_and_non_socket_agent_are_errors_without_path_disclosure(self):
        file = self.create_file("private-marker")
        stale = self.home / "stale"
        self.listen(stale).close()
        for value in (None, "", "relative", str(file), str(file) + "-missing", str(stale)):
            with self.subTest(value=value):
                if value is None:
                    del os.environ["SSH_AUTH_SOCK"]
                else:
                    os.environ["SSH_AUTH_SOCK"] = value
                with self.assertRaisesRegex(ValueError, "SSH_AUTH_SOCK") as error:
                    self.capture(ssh={"forward_agent": True})
                self.assertNotIn("private-marker", str(error.exception))

    def test_agent_recheck_tracks_socket_path_and_replacement(self):
        path = self.home / "agent"
        self.listen(path)
        os.environ["SSH_AUTH_SOCK"] = str(path)
        before = self.capture(ssh={"forward_agent": True})
        self.assertEqual(before, self.capture(ssh={"forward_agent": True}))
        moved = path.rename(self.home / "moved")
        self.listen(path)
        with self.subTest("new socket at same path"):
            self.assertNotEqual(before, self.capture(ssh={"forward_agent": True}))
        os.environ["SSH_AUTH_SOCK"] = str(moved)
        with self.subTest("same socket at new path"):
            self.assertNotEqual(before, self.capture(ssh={"forward_agent": True}))

    def test_untrusted_socket_paths_are_rejected_before_connect(self):
        path = self.home / "agent"
        alias = self.home / "alias"
        alias.symlink_to(path)
        linked = self.home / "linked"
        linked.symlink_to(self.home)
        other = self.workspace / "agent"
        listeners = [self.listen(path), self.listen(other)]
        for unsafe in (alias, linked / "agent", other, self.workspace / ".." / "home/agent"):
            os.environ["SSH_AUTH_SOCK"] = str(unsafe)
            with self.subTest(path=unsafe), self.assertRaisesRegex(ValueError, "SSH_AUTH_SOCK"):
                self.capture(ssh={"forward_agent": True})
        os.environ["SSH_AUTH_SOCK"] = str(path)
        with simulate_owner(path, os.getuid() + 1), self.assertRaisesRegex(ValueError, "SSH_AUTH_SOCK"):
            self.capture(ssh={"forward_agent": True})
        for listener in listeners:
            listener.setblocking(False)
            with self.subTest(listener=listener), self.assertRaises(BlockingIOError):
                listener.accept()[0].close()

    def test_command_selects_only_that_tools_default_files(self):
        for path in (".claude/CLAUDE.md", ".claude/rules/group/rule.md", ".claude/agents/dev.md",
                     ".claude/settings.json", ".claude/.credentials.json", ".claude/projects/x/session.jsonl",
                     ".codex/AGENTS.md", ".codex/auth.json", ".codex/config.toml"):
            self.create_file(path)
        for command in ("claude", "/opt/bin/claude", "codex", "/usr/bin/codex", "claude-dev", "bash"):
            with self.subTest(command=command):
                grants = capture_shares({}, [command, "claude"], self.workspace, use_config=True)
                expected = {
                    "claude": [self.mount(".claude/CLAUDE.md"), self.mount(".claude/rules", "directory"),
                               self.mount(".claude/agents", "directory")],
                    "codex": [self.mount(".codex/AGENTS.md")],
                }
                self.assertCountEqual(grants.mounts, expected.get(Path(command).name, []))

    def test_tool_toggles_and_whole_settings_file(self):
        for path in (".claude/CLAUDE.md", ".claude/rules/r.md", ".claude/agents/a.md", ".codex/AGENTS.md"):
            self.create_file(path)
        self.create_file(".claude/settings.json").write_text("not parsed")
        options = {"instructions": False, "rules": False, "agents": False, "settings": True}
        self.assertEqual(self.capture("claude", claude=options).mounts, (self.mount(".claude/settings.json"),))
        self.assertEqual(self.capture("codex", codex={"instructions": False}).mounts, ())

    def test_absent_tool_inputs_are_optional_only_when_implicit_or_inactive(self):
        for tool, keys in (("claude", ("instructions", "rules", "agents", "settings")), ("codex", ("instructions",))):
            self.assertEqual(self.capture(tool).mounts, ())
            for key in keys:
                options = {tool: {key: True}}
                self.assertEqual(self.capture(**options).mounts, ())
                with self.subTest(tool=tool, key=key), self.assertRaisesRegex(ValueError, key):
                    self.capture(tool, **options)

    def test_only_direct_user_skills_under_the_selected_tools_root(self):
        roots = {"claude": ".claude/skills", "codex": ".agents/skills"}
        for root in (*roots.values(), ".codex/skills"):
            for path in ("bar/SKILL.md", "foo/SKILL.md", "README.md", "unrelated/child/SKILL.md"):
                self.create_file(f"{root}/{path}")
        for tool, root in roots.items():
            expected = [self.mount(f"{root}/{name}", "directory") for name in ("bar", "foo")]
            for options, grants in (({}, expected), ({"skills": ["*"]}, expected), ({"skills": ["foo"]}, expected[1:]),
                                    ({"skills": []}, [])):
                with self.subTest(tool=tool, options=options):
                    actual = self.capture(tool, **{tool: options})
                    self.assertCountEqual(actual.mounts, grants)
                    self.assertEqual(self.capture(tool, **{tool: options}), actual)
        self.assertEqual(self.capture().mounts, ())

    def test_explicit_skills_must_exist_under_the_exact_name(self):
        with self.subTest("absent"), self.assertRaisesRegex(ValueError, "skills"):
            self.capture("codex", codex={"skills": ["*"]})
        self.create_file(".agents/skills/foo/SKILL.md")
        self.create_file(".agents/skills/unrelated/file")
        for name in ("absent", "Foo", "unrelated"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "skills"):
                self.capture("codex", codex={"skills": [name]})

    def test_refuses_symlinks_at_every_level_of_a_skill_path(self):
        leaf = self.create_file(".agents/skills/demo/SKILL.md")
        self.assertEqual(self.capture("codex").mounts, (self.mount(".agents/skills/demo", "directory"),))
        for path in (leaf, leaf.parent, leaf.parents[1], leaf.parents[2], self.home):
            with self.subTest(path=path):
                original = path.rename(self.home.parent / "original")
                path.symlink_to(original)
                try:
                    with self.assertRaises(ValueError):
                        self.capture("codex")
                    config = {"skills": [], "instructions": False}
                    self.assertEqual(self.capture("codex", ssh={"known_hosts": False}, codex=config).mounts, ())
                finally:
                    path.unlink()
                    original.rename(path)
        alias = self.home.parent / "alias"
        alias.symlink_to(self.home.parent)
        for home in (alias / "home", Path("relative"), self.home / ".." / "home"):
            with self.subTest(home=home), patch.dict(os.environ, HOME=str(home)), self.assertRaises(ValueError):
                self.capture("codex")

    def test_unavailable_or_wrong_kind_sources_are_not_optional(self):
        source = self.create_file(".ssh/known_hosts")
        source.unlink()
        secret = self.create_file(".ssh/private")
        for create in (lambda: source.symlink_to(secret), lambda: source.symlink_to("absent"),
                       lambda: source.hardlink_to(secret), lambda: os.mkfifo(source), source.mkdir):
            create()
            try:
                with self.subTest(create=create), self.assertRaisesRegex(ValueError, "known_hosts"):
                    self.capture()
                self.assertEqual(self.capture(ssh={"known_hosts": False}).mounts, ())
            finally:
                if source.is_dir():
                    source.rmdir()
                else:
                    source.unlink()
        self.create_file(".claude/rules")
        with self.assertRaisesRegex(ValueError, "rules"):
            self.capture("claude")

    def test_trusted_owner_and_modes_required_from_home_through_selected_sources(self):
        source = self.create_file(".agents/skills/cli/SKILL.md")
        self.create_file(".ssh/known_hosts")
        for path in (self.home, *source.parents[:3], source, self.home / ".ssh/known_hosts"):
            with self.subTest(owner=path), simulate_owner(path, os.getuid() + 1), self.assertRaises(ValueError):
                self.capture("codex")
            mode = path.stat().st_mode
            for unsafe in (mode | 0o020, mode | 0o002, 0):
                path.chmod(unsafe)
                try:
                    with self.subTest(path=path, mode=unsafe), self.assertRaises(ValueError):
                        self.capture("codex")
                finally:
                    path.chmod(mode)
        self.assertEqual(len(self.capture("codex").mounts), 2)

    def test_directory_grants_check_only_the_selected_subtrees_and_never_follow_links(self):
        secret = self.create_file(".ssh/private")
        secret.write_text("do not expose")
        self.create_file(".claude/skills/ok/SKILL.md")
        self.create_file(".claude/skills/review/SKILL.md")
        target = self.create_file(".claude/skills/review/lib/private-marker")
        target.unlink()
        target.symlink_to(secret.parent)
        self.assertEqual(self.capture("claude", claude={"skills": ["ok"]}).mounts,
                         (self.mount(".claude/skills/ok", "directory"),))
        with self.subTest("symlink"):
            with self.assertRaises(ValueError) as error:
                self.capture("claude")
            self.assertNotIn("private-marker", str(error.exception))
            self.assertNotIn("do not expose", str(error.exception))
        target.unlink()
        target.hardlink_to(secret)
        with self.subTest("hardlink"), self.assertRaises(ValueError):
            self.capture("claude")
        target.unlink()
        target.touch()
        target.chmod(0o666)
        with self.subTest("writable child"), self.assertRaises(ValueError):
            self.capture("claude")
        target.chmod(0o600)
        self.assertEqual(len(self.capture("claude").mounts), 2)
        self.create_file(".claude/rules/x/rule.md").parent.chmod(0o777)
        with self.subTest("writable directory"), self.assertRaises(ValueError):
            self.capture("claude")

    def test_no_share_can_overlap_the_writable_workspace(self):
        self.create_file(".ssh/known_hosts")
        self.create_file(".claude/rules/group/file")
        self.create_file(".claude/skills/demo/SKILL.md")
        alias = self.workspace / "alias"
        alias.symlink_to(self.home / ".claude/skills")
        for workspace in (self.home / ".ssh", self.home / ".claude", self.home / ".claude/rules/group",
                          self.home / ".claude/skills/demo", alias):
            with self.subTest(workspace=workspace), self.assertRaisesRegex(ValueError, "workspace"):
                capture_shares({}, ["claude"], workspace, use_config=True)
        sibling = self.home / ".claude/project"
        sibling.mkdir()
        self.assertEqual(len(capture_shares({}, ["claude"], sibling, use_config=True).mounts), 3)

    def test_writable_workspace_is_not_an_input_to_skill_discovery(self):
        directory = self.create_file(".agents/skills/demo/SKILL.md").parents[1]
        with (
            patch("os.listdir", side_effect=AssertionError("read workspace")),
            self.assertRaisesRegex(ValueError, "workspace"),
        ):
            capture_shares({}, ["codex"], directory, use_config=True)

    def test_a_link_substituted_during_directory_inspection_is_not_admitted(self):
        source = self.create_file(".ssh/known_hosts")
        private = self.create_file(".ssh/private")
        self.create_file(".claude/rules/test.md")
        list_directory = os.listdir

        def substitute(*args, **kwargs):
            if not source.is_symlink():
                source.unlink()
                source.symlink_to(private)
            return list_directory(*args, **kwargs)

        with patch("os.listdir", substitute), self.assertRaises(ValueError):
            self.capture("claude")
        self.assertTrue(source.is_symlink())

    def test_symlink_cannot_redirect_skill_discovery_after_lookup(self):
        directory = self.create_file(".agents/skills/demo/SKILL.md").parents[1]
        target = self.home / ".ssh"
        target.mkdir()
        original = directory.stat()
        read_stat = os.stat

        def substitute(*args, **kwargs):
            info = read_stat(*args, **kwargs)
            if os.path.samestat(original, info):
                directory.rename(self.home / "old")
                directory.symlink_to(target)
            return info

        with patch("os.stat", substitute), self.assertRaises((OSError, ValueError)):
            self.capture("codex")
        self.assertTrue(directory.is_symlink())

    def test_a_checked_directory_cannot_be_replaced_by_an_unchecked_tree(self):
        roots = [self.create_file(f".claude/{name}/file").parent for name in ("rules", "agents")]
        visited = []
        list_directory = os.listdir

        def substitute(directory):
            info = os.fstat(directory) if isinstance(directory, int) else os.stat(directory)
            for root in roots:
                if os.path.samestat(root.stat(), info) and root not in visited:
                    visited.append(root)
                    if len(visited) == 2:
                        first = visited[0]
                        first.rename(self.workspace / "original")
                        first.mkdir()
                        (first / "link").symlink_to(self.workspace)
            return list_directory(directory)

        with patch("os.listdir", substitute), self.assertRaises(ValueError):
            self.capture("claude")
        self.assertEqual(len(visited), 2)

    def test_recapture_distinguishes_new_roots_at_the_same_path(self):
        file = self.create_file(".ssh/known_hosts")
        directory = self.create_file(".claude/agents/reviewer.md").parent
        for path, recreate in ((file, file.touch), (directory, directory.mkdir)):
            with self.subTest(path=path):
                before = self.capture("claude")
                self.assertEqual(before, self.capture("claude"))
                path.rename(self.workspace / path.name)
                recreate()
                self.assertNotEqual(before, self.capture("claude"))

    def test_home_and_discovered_skills_cannot_inject_mount_options(self):
        for name in ("bad,source=evil", "bad:rw", "unsafe*", "bad\nname"):
            with self.subTest(name=name):
                source = self.create_file(f".claude/skills/{name}/SKILL.md")
                try:
                    with self.assertRaises(ValueError):
                        self.capture("claude")
                finally:
                    source.unlink()
                    source.parent.rmdir()
        self.create_file(".ssh/known_hosts")
        invalid = self.home.rename(self.home.parent / "h,readonly")
        with patch.dict(os.environ, HOME=str(invalid)), self.assertRaises(ValueError):
            self.capture()

    def test_capture_rejects_malformed_settings_even_for_unselected_tools(self):
        for defaults in ({"ssh": {"known_hosts": "false"}}, {"codex": {"skills": ["../auth"]}}, {"claude": 1}):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError):
                self.capture(**defaults)

    def test_unset_home_must_not_fall_back_to_the_account_directory(self):
        del os.environ["HOME"]
        with patch.object(Path, "home", return_value=self.home), self.assertRaisesRegex(ValueError, "HOME"):
            self.capture()

    def test_no_config_bypasses_host_lookups_and_grants(self):
        self.create_file(".ssh/known_hosts")
        defaults = {"ssh": {"forward_agent": True}, "claude": {"settings": True}}
        with patch.object(Path, "home", side_effect=AssertionError("host lookup")):
            shares = capture_shares(defaults, ["claude"], self.workspace, use_config=False)
        self.assertEqual(shares.mounts, ())
        self.assertFalse(shares.forward_agent)

    def test_explicit_known_hosts_requires_a_source_and_false_omits_it(self):
        with self.subTest("missing"), self.assertRaisesRegex(ValueError, "known_hosts"):
            self.capture(ssh={"known_hosts": True})
        self.create_file(".ssh/known_hosts")
        self.assertEqual(self.capture(ssh={"known_hosts": False}).mounts, ())
        self.assertEqual(self.capture(ssh={"known_hosts": True}).mounts, (self.mount(".ssh/known_hosts"),))

    def test_only_known_hosts_by_default(self):
        self.create_file(".ssh/id_ed25519")
        self.create_file(".ssh/config")
        self.assertEqual(self.capture().mounts, ())
        self.create_file(".ssh/known_hosts")
        shares = self.capture()
        instance = Instance("vm", "token", self.workspace, {}, mounts=shares.mounts, forward_agent=shares.forward_agent)
        self.assertEqual(instance.mounts, (self.mount(".ssh/known_hosts"),))
        self.assertFalse(instance.forward_agent)
