from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from sbx.runtime.container import BindMount, Instance
from sbx.workspace.shares import capture_shares, require_shares, validate_share_settings
from sbx.settings import merge_launch_defaults, parse_yaml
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

    def test_share_requires_a_list_of_paths_or_closed_mappings(self):
        for entries in ([], ["~/a"], [{"source": "~/a"}], [{"source": "~/a", "target": "/mnt/b", "writable": True}]):
            validate_share_settings({"share": entries})
        for entries in (None, False, "~/a", {}, [None], [False], [[]], [{}], [{"target": "~/a"}],
                        [{"source": 1}], [{"source": "~/a", "target": None}], [{"source": "~/a", "mode": "rw"}],
                        *([{"source": "~/a", "writable": value}] for value in (None, 0, 1, "false"))):
            with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "share"):
                validate_share_settings({"share": entries})

    def test_share_paths_are_literal_before_home_expansion_or_normalization(self):
        with patch.object(Path, "home", side_effect=AssertionError("host lookup")):
            validate_share_settings({"share": ["~/.tool/scripts/α file", "/references",
                                               {"source": "/outside", "target": "~/docs"}]})
            for path in ("", "/", "~", "~/", "relative", "~name/file", "~/a/", "~//a", "~/./a", "~/../a",
                         "//mnt/a", "/mnt/./a", "/mnt/a/../b", "~/a:rw", "~/a,ro", "~/a=b", r"~/a\b", "~/x ",
                         "~/a\x00b", "~/a\nb", "~/$USER", "~/a*", "~/a?", "~/[ab]"):
                for field in ("source", "target"):
                    entry = {"source": "~/file", "target": "/mnt/name", field: path}
                    with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "share"):
                        validate_share_settings({"share": [entry]})
            for target in ("/workspace/file", "/etc/a", "~/.sbx/state", "~/.claude", "~/.claude/skills/item"):
                for entry in (target, {"source": "~/other", "target": target}):
                    with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "share"):
                        validate_share_settings({"share": [entry]})

    def test_share_paths_cannot_repeat_or_nest_in_either_order_even_before_selection(self):
        validate_share_settings({"share": ["~/docs", "~/docs-old"]})
        for source, target in (("~/docs", "~/other"), ("~/docs/a", "~/other"),
                               ("~/other", "/home/sandbox/docs"), ("~/other", "~/docs/a")):
            other = {"source": source, "target": target}
            for entries in (["~/docs", other], [other, "~/docs"]):
                with self.subTest(entries=entries), self.assertRaisesRegex(ValueError, "share"):
                    validate_share_settings({"share": entries})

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

    def forbid_listing(self, *directories):
        # Guard lookups must not trigger the test's os.stat substitution.
        read_stat = os.stat
        forbidden = {directory: read_stat(directory) for directory in directories}

        def guard(enumerate_directory):
            def list_directory(path=None):
                info = os.fstat(path) if isinstance(path, int) else read_stat("." if path is None else path)
                for directory, identity in forbidden.items():
                    self.assertFalse(os.path.samestat(info, identity), f"listed {directory}")
                return enumerate_directory(path)

            return list_directory

        return patch.multiple(os, listdir=guard(os.listdir), scandir=guard(os.scandir))

    def listen(self, path):
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(path))
        listener.listen(8)
        listener.settimeout(1)
        return listener

    def test_additional_file_keeps_its_logical_name_and_tracks_the_verified_link_target(self):
        file = self.create_file("scripts/status")
        (self.home / ".tool").symlink_to("scripts")
        (file.parent / "status line").symlink_to("status")
        settings = parse_yaml(b"share: ['~/.tool/status line']")
        for command in ("bash", "claude", "codex"):
            with self.subTest(command=command):
                shares = require_shares(settings, {"identity": {"command": [command]}}, self.workspace, use_config=True)
                self.assertEqual(shares.mounts, (
                    BindMount(str(file), "/home/sandbox/.tool/status line", "file", writable=False),
                ))
                self.assertEqual(shares.mount_ids, ((file.stat().st_dev, file.stat().st_ino),))
                self.assertEqual(shares.additional_sources, ("~/.tool/status line",))
        file.rename(self.home / "old")
        with self.assertRaisesRegex(SystemExit, "cannot verify host shares"):
            require_shares(settings, {"identity": {"command": ["bash"]}}, self.workspace, use_config=True)
        file.touch()
        self.assertNotEqual(self.capture(**settings), shares)

    def test_additional_mounts_keep_their_sources_and_identities_in_either_config_order(self):
        self.create_file(".ssh/known_hosts")
        self.create_file(".claude/CLAUDE.md")
        builtins = self.capture("claude", claude={"sessions": True})
        output = self.home.parent / "output"
        output.mkdir()
        docs = self.create_file("docs/file").parent
        (docs / "external").symlink_to(self.workspace)
        entries = [{"source": str(output), "target": "/mnt/out", "writable": True},
                   {"source": "~/docs", "target": "~/my docs"}]
        shares = self.capture("claude", claude={"sessions": True}, share=entries)
        start = len(builtins.mounts)
        self.assertEqual(shares.mounts[:start], builtins.mounts)
        self.assertEqual(shares.mount_ids[:start], builtins.mount_ids)
        grants = zip(shares.additional_sources, shares.mounts[start:], shares.mount_ids[start:], strict=True)
        self.assertCountEqual(grants, [
            ("~/docs", BindMount(str(docs), "/home/sandbox/my docs", "directory", writable=False),
             (docs.stat().st_dev, docs.stat().st_ino)),
            (str(output), BindMount(str(output), "/mnt/out", "directory", writable=True),
             (output.stat().st_dev, output.stat().st_ino)),
        ])
        self.assertEqual(self.capture("claude", claude={"sessions": True}, share=entries[::-1]), shares)

    def test_project_list_replaces_only_additional_shares_without_probing_overridden_sources(self):
        self.create_file(".ssh/known_hosts")
        file = self.create_file("file")
        host = parse_yaml(b"share: ['~/absent']")
        read_stat = os.stat

        def guard(path, *args, **kwargs):
            self.assertNotIn("absent", str(path))
            return read_stat(path, *args, **kwargs)

        with patch("os.stat", guard):
            validate_share_settings(host)
            self.assertEqual(self.capture(**merge_launch_defaults(host, {"share": []})), self.capture())
            project = {"share": [{"source": "~/file", "target": "/references"}]}
            self.assertEqual(self.capture(**merge_launch_defaults(host, project)).mounts, (
                self.mount(".ssh/known_hosts"), BindMount(str(file), "/references", "file", writable=False),
            ))
        with self.assertRaisesRegex(ValueError, "share"):
            self.capture(**merge_launch_defaults(host, {}))

    def test_additional_shares_require_safe_regular_files_and_trusted_trees(self):
        file = self.create_file("tree/group/file")
        folder = file.parent
        for writable in (False, True):
            for source in ("~/tree", "~/tree/group/file"):
                settings = [{"source": source, "writable": writable}]
                self.capture(share=settings)
                for path in (folder, file):
                    with self.subTest(source=source, owner=path), simulate_owner(path, os.getuid() + 1):
                        with self.assertRaises(ValueError):
                            self.capture(share=settings)
                    mode = path.stat().st_mode
                    path.chmod(mode | 0o020)
                    with self.subTest(source=source, writable=path), self.assertRaises(ValueError):
                        self.capture(share=settings)
                    path.chmod(mode)
                copy = self.home / "copy"
                copy.hardlink_to(file)
                with self.subTest(source=source, hardlink=True), self.assertRaises(ValueError):
                    self.capture(share=settings)
                copy.unlink()
                file.unlink()
                os.mkfifo(file)
                with self.subTest(source=source, fifo=True), self.assertRaises(ValueError):
                    self.capture(share=settings)
                file.unlink()
                file.touch()

    def test_writable_sources_require_writable_canonical_roots_and_link_free_paths_and_trees(self):
        file = self.create_file("data/group/index")
        for source in (file, file.parent):
            entry = {"source": str(source), "target": "/mnt/data", "writable": True}
            self.assertTrue(self.capture(share=[entry]).mounts[0].is_writable)
            mode = source.stat().st_mode
            source.chmod(mode & ~0o200)
            self.capture(share=[entry | {"writable": False}])
            with self.subTest(readonly=source), self.assertRaises(ValueError):
                self.capture(share=[entry])
            source.chmod(mode)
            alias = source.with_name(source.name.upper())
            if alias.exists():
                with self.subTest(alias=alias), self.assertRaises(ValueError):
                    self.capture(share=[entry | {"source": str(alias)}])
        (self.home / "link").symlink_to("data")
        (file.parent / "copy").symlink_to("index")
        for source in ("~/link/group/index", "~/data/group/copy", "~/data", "~/link"):
            self.capture(share=[source])
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.capture(share=[{"source": source, "writable": True}])

    def test_shares_must_not_enter_or_surround_protected_host_paths(self):
        self.create_file("safe")
        (self.home / "home").symlink_to(".")
        self.workspace = self.workspace / "nested"
        self.workspace.mkdir()
        (self.workspace / ".sbx").mkdir()
        (self.workspace / ".sbx/config.yaml").touch()
        private = self.home / ".sbx"
        history = self.home / ".claude/projects"
        history.mkdir(parents=True)
        with self.subTest("missing private root"), self.forbid_listing(self.home), self.assertRaises(ValueError):
            self.capture(share=["~/home"])
        for source in (history, self.workspace.parent, self.workspace / ".sbx/config.yaml"):
            entry = {"source": str(source), "target": "/mnt/x"}
            with self.subTest(source=source), self.forbid_listing(source.parent if source.is_file() else source):
                with self.assertRaises(ValueError):
                    self.capture("claude", claude={"sessions": True}, share=[entry])
            self.assertFalse(private.exists())
            self.assertEqual(list(history.iterdir()), [])
        alias = self.home / "project"
        alias.symlink_to(self.workspace)
        entry = {"source": str(self.workspace.parent), "target": "/mnt/data"}
        with self.forbid_listing(self.workspace.parent), self.assertRaises(ValueError):
            capture_shares({"share": [entry]}, ["bash"], alias, use_config=True)
        key = "".join(char if char.isalnum() else "-" for char in str(self.workspace))
        bucket = history / key
        for protected in (private, bucket, self.workspace):
            protected.mkdir(exist_ok=True)
            (protected / "file").touch()
            alias = self.home / "alias"
            through = protected / os.path.relpath(self.home / "safe", protected)
            for target in (protected, protected / "file", through):
                alias.symlink_to(target)
                with self.subTest(target=target), self.forbid_listing(protected), self.assertRaises(ValueError):
                    self.capture("claude", claude={"sessions": True}, share=["~/alias"])
                alias.unlink()
        self.assertFalse((private / "state").exists())

    def test_physical_conflicts_include_links_and_intermediate_directories_in_both_orders(self):
        file = self.create_file("group/file")
        folder = file.parent
        self.create_file("safe")
        (self.home / "alias").symlink_to(folder)
        (self.home / "through").symlink_to("group/../safe")
        (folder / "outside").symlink_to("../safe")
        for first, second in (("~/group/file", "~/alias/file"), ("~/alias", "~/group"), ("~/alias", "~/group/file"),
                              ("~/group", "~/alias/file"), ("~/alias", "~/group/outside"), ("~/group", "~/through")):
            for sources in ((first, second), (second, first)):
                entries = [{"source": source, "target": dest} for source, dest in zip(sources, ("~/a", "~/b"))]
                with self.subTest(sources=sources), self.forbid_listing(folder), self.assertRaises(ValueError):
                    self.capture("claude", claude={"sessions": True}, share=entries)
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".sbx").exists())

    def test_physical_conflicts_include_selected_managed_grants_in_either_direction(self):
        rules = self.create_file(".claude/rules/rule").parent
        hosts = self.create_file(".ssh/known_hosts")
        other = self.create_file("other")
        bridge = self.create_file("bridge/marker").parent
        hosts.unlink()
        hosts.symlink_to("../bridge/../other")
        for source in (rules, rules / "rule", rules.parent, hosts, other, hosts.parent, bridge):
            entry = {"source": str(source), "target": "/mnt/x"}
            with self.subTest(source=source), self.assertRaises(ValueError):
                self.capture("claude", share=[entry])
            self.capture("bash", ssh={"known_hosts": False}, share=[entry])

    def test_file_access_must_agree_with_all_grants_from_the_same_physical_parent(self):
        first = self.create_file("data/one")
        self.create_file("data/two")
        self.create_file("other/file")
        (self.home / "alias").symlink_to("data")
        (first.parent / "link").symlink_to("one")
        (first.parent / "sub").mkdir()
        (first.parent / "sub/back").symlink_to("../one")
        (self.home / "other/absolute").symlink_to(first)
        writable = {"source": "~/data/two", "writable": True}
        self.capture(share=["~/data/one", "~/alias/two"])
        self.capture(share=[writable, {"source": "~/data/one", "writable": True}])
        self.capture(share=[writable, "~/other/file"])
        for source in ("~/data/one", "~/alias/one", "~/data/link", "~/data/sub/back", "~/other/absolute"):
            for target in ("~/a", "~/z"):
                readonly = {"source": source, "target": target}
                with self.subTest(source=source, target=target), self.assertRaises(ValueError):
                    self.capture("claude", claude={"sessions": True}, share=[writable, readonly])
        with self.subTest("no history created"):
            self.assertFalse((self.home / ".claude").exists())
        known = self.home / ".ssh/known_hosts"
        known.parent.mkdir()
        known.symlink_to(first)
        self.capture(share=["~/data/two"])
        with self.assertRaises(ValueError):
            self.capture(share=[writable])

    def test_recapture_distinguishes_replaced_hops_even_with_the_same_physical_file(self):
        file = self.create_file("data/file")
        link = self.home / "link"
        link.symlink_to(file)
        before = self.capture(share=["~/link"])
        link.rename(self.home / "old-link")
        link.symlink_to(file)
        after = self.capture(share=["~/link"])
        self.assertNotEqual(before, after)
        old = file.parent.rename(self.home / "old-data")
        file.parent.mkdir()
        (old / "file").rename(file)
        self.assertNotEqual(after, self.capture(share=["~/link"]))

    def test_recheck_uses_the_logical_source_and_original_access_after_scanning_trees(self):
        file = self.create_file("data/file")
        link = self.home / "link"
        link.symlink_to(file)
        (self.home / "scan").mkdir()
        list_directory = os.listdir
        for change in ("link", "write permission", "parent"):
            def substitute(directory):
                if change == "link":
                    link.rename(self.home / "old-link")
                    link.symlink_to(file)
                elif change == "parent":
                    old = file.parent.rename(self.home / "old-data")
                    file.parent.mkdir()
                    (old / "file").rename(file)
                else:
                    file.chmod(0o400)
                return list_directory(directory)

            writable = change != "link"
            entry = {"source": "~/data/file" if writable else "~/link", "target": "/mnt/item", "writable": writable}
            with self.subTest(change=change), patch("os.listdir", substitute), self.assertRaises(ValueError):
                self.capture(share=[entry, "~/scan"])
            file.chmod(0o600)

    def test_recheck_rejects_a_new_route_through_a_writable_grant_to_the_same_file(self):
        file = self.create_file("file")
        link = self.home / "alias"
        link.symlink_to(file)
        (self.home / "output").mkdir()
        list_directory = os.listdir

        def redirect(directory):
            if os.readlink(link) == str(file):
                link.rename(self.home / "old")
                link.symlink_to("output/../file")
            return list_directory(directory)

        entries = ["~/alias", {"source": "~/output", "writable": True}]
        with patch("os.listdir", redirect), self.assertRaises(ValueError):
            self.capture("claude", claude={"sessions": True}, share=entries)
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".sbx").exists())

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

    def test_linked_skill_roots_and_parents_keep_logical_names_and_selection(self):
        for tool, root in (("codex", ".agents/skills"), ("claude", ".claude/skills")):
            skill = self.create_file(f"{root}/demo/SKILL.md").parent
            self.create_file(f"{root}/other/SKILL.md")
            for path in (skill.parent, skill.parents[1]):
                with self.subTest(tool=tool, path=path):
                    original = path.rename(self.home.parent / "original")
                    path.symlink_to(original)
                    try:
                        expected = BindMount(str(original / skill.relative_to(path)),
                                             f"/home/sandbox/{root}/demo", "directory")
                        grants = self.capture(tool, **{tool: {"skills": ["demo"]}})
                        self.assertEqual(grants.mounts, (expected,))
                        self.assertEqual(self.capture(tool, **{tool: {"skills": []}}).mounts, ())
                    finally:
                        path.unlink()
                        original.rename(path)

    def test_linked_skills_mount_only_the_selected_directories_under_their_logical_names(self):
        physical = self.home.parent / "original"
        physical.mkdir()
        (physical / "SKILL.md").touch()
        (self.home / "alias").symlink_to(physical)
        for tool, root in (("codex", ".agents/skills"), ("claude", ".claude/skills")):
            directory = self.home / root
            directory.mkdir(parents=True)
            (directory / "demo").symlink_to("../../alias")
            expected = BindMount(str(physical), f"/home/sandbox/{root}/demo", "directory")
            for options in ({}, {"skills": ["*"]}, {"skills": ["demo"]}, {"skills": []}):
                with self.subTest(tool=tool, options=options):
                    grants = self.capture(tool, **{tool: options})
                    self.assertEqual(grants.mounts, () if options.get("skills") == [] else (expected,))
            with self.assertRaisesRegex(ValueError, "skills"):
                self.capture(tool, **{tool: {"skills": [physical.name]}})

    def test_auto_discovery_warns_for_broken_skills_but_still_checks_permissions(self):
        skill = self.create_file(".agents/skills/ok/SKILL.md").parent
        self.create_file(".agents/skills/private-readme")
        link = skill.parent / "demo"
        expected = (self.mount(".agents/skills/ok", "directory"),)
        for target in ("private-missing", "demo", "private-readme/child"):
            link.symlink_to(target)
            for options in ({}, {"skills": ["*"]}):
                with self.subTest(target=target, options=options), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.capture("codex", codex=options).mounts, expected)
                    self.assertIn("demo", errors.getvalue())
                    self.assertNotIn("private-", errors.getvalue())
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "demo"):
                self.capture("codex", codex={"skills": ["demo"]})
            link.unlink()
        skill.rename(self.home / "private-skill")
        link.symlink_to("../../private-skill")
        (self.home / "private-skill").chmod(0o777)
        with self.assertRaisesRegex(ValueError, "demo.*writable"):
            self.capture("codex")
        link.unlink()
        link.symlink_to("absent")
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "requires user skills"):
            self.capture("codex", codex={"skills": ["*"]})

    def test_broken_skill_warnings_do_not_echo_control_characters_or_link_targets(self):
        root = self.home / ".agents/skills"
        root.mkdir(parents=True)
        (root / "invalid\nname").symlink_to("private-marker")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.capture("codex").mounts, ())
        self.assertIn("codex", errors.getvalue())
        self.assertNotIn("invalid\nname", errors.getvalue())
        self.assertNotIn("private-marker", errors.getvalue())

    def test_relative_skill_marker_links_can_reach_a_regular_file_in_the_same_skill(self):
        guide = self.create_file(".agents/skills/demo/guide.md")
        skill = guide.parent
        (skill / "docs").mkdir()
        (skill / "docs/main").symlink_to("../guide.md")
        (skill / "current").symlink_to("docs")
        marker = skill / "SKILL.md"
        marker.symlink_to("current/main")
        for options in ({}, {"skills": ["*"]}, {"skills": ["demo"]}):
            with self.subTest(options=options):
                grants = self.capture("codex", codex=options)
                self.assertEqual(grants.mounts, (self.mount(".agents/skills/demo", "directory"),))
                self.assertEqual(os.readlink(marker), "current/main")
        guide.chmod(0o666)
        with self.assertRaises(ValueError):
            self.capture("codex")

    def test_skill_marker_checks_every_hop_not_just_the_final_target(self):
        guide = self.create_file(".claude/skills/demo/guide.md")
        skill = guide.parent
        (skill / "parent").symlink_to("..")
        (skill / "absolute").symlink_to(guide)
        (skill / "folder").mkdir()
        (skill.parent / "other.md").touch()
        marker = skill / "SKILL.md"
        for target in ("../other.md", "../demo/guide.md", "parent/demo/guide.md", "absolute", "folder"):
            marker.symlink_to(target)
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "SKILL.md"):
                self.capture("claude", claude={"skills": ["demo"]})
            marker.unlink()

    def test_discovery_warns_and_skips_broken_skill_markers_but_named_skills_still_require_them(self):
        root = self.create_file(".agents/skills/ok/SKILL.md").parents[1]
        skill = self.create_file("private-skill/guide.md").parent
        (root / "demo").symlink_to(skill)
        marker = skill / "SKILL.md"
        expected = (self.mount(".agents/skills/ok", "directory"),)
        for target in ("missing-private-file", "SKILL.md", "guide.md/child"):
            marker.symlink_to(target)
            for options in ({}, {"skills": ["*"]}):
                with self.subTest(target=target, options=options), redirect_stderr(io.StringIO()) as errors:
                    self.assertEqual(self.capture("codex", codex=options).mounts, expected)
                    self.assertIn("demo", errors.getvalue())
                    self.assertIn("SKILL.md", errors.getvalue())
                    self.assertNotIn("private", errors.getvalue())
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "SKILL.md"):
                self.capture("codex", codex={"skills": ["demo"]})
            marker.unlink()
        (root / "ok/SKILL.md").unlink()
        marker.symlink_to("absent")
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "requires user skills"):
            self.capture("codex", codex={"skills": ["*"]})

    def test_absolute_skill_marker_links_and_aliased_home_are_rejected(self):
        leaf = self.create_file(".agents/skills/demo/SKILL.md")
        self.assertEqual(self.capture("codex").mounts, (self.mount(".agents/skills/demo", "directory"),))
        for path in (leaf, self.home):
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

    def test_known_hosts_shares_only_the_link_target_at_the_original_destination(self):
        target = self.create_file(".ssh/private")
        (target.parent / "known_hosts").symlink_to(target)
        self.create_file(".ssh/id_ed25519")
        expected = BindMount(str(target), "/home/sandbox/.ssh/known_hosts", "file")
        for command in ("bash", "claude", "codex"):
            with self.subTest(command=command):
                self.assertEqual(self.capture(command).mounts, (expected,))
                self.assertEqual(self.capture(command, ssh={"known_hosts": False}).mounts, ())

    def test_read_only_sources_follow_chains_from_linked_parents_without_mounting_siblings(self):
        hosts = self.create_file("files/hosts")
        settings = self.home.parent / "settings"
        settings.touch()
        instructions = self.create_file("files/guide")
        rules = self.create_file("files/policies/style.md").parent
        self.create_file("files/unselected")
        for name in (".ssh", ".codex", ".claude"):
            (self.home / name).symlink_to("aliases")
        aliases = self.home / "aliases"
        aliases.mkdir()
        (aliases / "known_hosts").symlink_to("../files/hosts")
        (aliases / "settings.json").symlink_to(settings)
        (aliases / "AGENTS.md").symlink_to("CLAUDE.md")
        (aliases / "CLAUDE.md").symlink_to("../files/guide")
        (aliases / "rules").symlink_to(self.home / "policies")
        (self.home / "policies").symlink_to("files/policies")
        known = BindMount(str(hosts), "/home/sandbox/.ssh/known_hosts", "file")
        self.assertCountEqual(self.capture("claude", claude={"settings": True}).mounts, [
            known, BindMount(str(instructions), "/home/sandbox/.claude/CLAUDE.md", "file"),
            BindMount(str(settings), "/home/sandbox/.claude/settings.json", "file"),
            BindMount(str(rules), "/home/sandbox/.claude/rules", "directory"),
        ])
        self.assertCountEqual(self.capture("codex").mounts, [
            known, BindMount(str(instructions), "/home/sandbox/.codex/AGENTS.md", "file"),
        ])
        with self.assertRaisesRegex(ValueError, "claude.agents"):
            self.capture("claude", claude={"agents": True})

    def test_broken_or_looping_source_links_are_not_missing_defaults(self):
        link = self.home / ".ssh"
        other = self.home / "private-marker"
        for target, reason in (("missing", "broken"), (link, "loop")):
            with self.subTest(reason=reason):
                link.symlink_to(other)
                other.symlink_to(target)
                with self.assertRaisesRegex(ValueError, f"known_hosts.*{reason}") as error:
                    self.capture()
                self.assertNotIn(other.name, str(error.exception))
                self.assertEqual(self.capture(ssh={"known_hosts": False}).mounts, ())
            link.unlink()
            other.unlink()

    def test_source_links_check_each_hop_before_traversing_back_out(self):
        target = self.create_file("files/private-target")
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        intermediate = self.home / "private-marker"
        intermediate.mkdir()
        link.symlink_to("../private-marker/../files/private-target")
        with self.subTest("workspace"), self.assertRaisesRegex(ValueError, "known_hosts.*workspace"):
            capture_shares({}, ["bash"], intermediate, use_config=True)
        for path in (intermediate, target.parent, target):
            with self.subTest(owner=path), simulate_owner(path, os.getuid() + 1):
                with self.assertRaisesRegex(ValueError, "known_hosts.*owned") as error:
                    self.capture()
                self.assertNotIn(path.name, str(error.exception))
            mode = path.stat().st_mode
            path.chmod(0o777)
            try:
                with self.subTest(writable=path), self.assertRaisesRegex(ValueError, "known_hosts.*writable"):
                    self.capture()
            finally:
                path.chmod(mode)
        self.assertEqual(self.capture().mounts[0].source, str(target))
        link.unlink()
        link.symlink_to("../../home/files/private-target")
        self.assertEqual(self.capture().mounts[0].source, str(target))

    def test_unavailable_or_wrong_kind_sources_are_not_optional(self):
        source = self.create_file(".ssh/known_hosts")
        source.unlink()
        secret = self.create_file(".ssh/private")
        for create in (lambda: source.symlink_to("absent"),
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

    def test_link_targets_cannot_bypass_file_and_mount_path_checks(self):
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        private = self.create_file("files/private-marker")
        (private.parent / "copy").hardlink_to(private)
        fifo = private.parent / "pipe"
        os.mkfifo(fifo)
        invalid = self.create_file("files/private-marker:rw")
        for target in (private, fifo, private.parent, invalid):
            link.symlink_to(target)
            with self.subTest(target=target):
                with self.assertRaisesRegex(ValueError, "known_hosts") as error:
                    self.capture()
                self.assertNotIn("private-marker", str(error.exception))
            link.unlink()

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

    def test_links_inside_read_only_directories_do_not_change_the_grants(self):
        rules = self.create_file(".claude/rules/group/rule.md").parent
        agents = self.create_file(".claude/agents/agent.md").parent
        skill = self.create_file(".agents/skills/demo/SKILL.md").parent
        links = {
            rules / "local": "rule.md",
            rules / "loop": "loop",
            agents / "missing": "../absent",
            agents / "project": "/workspace",
            skill / "outside": str(self.workspace),
        }
        # Symlink mode bits do not grant write access to the link target.
        os.umask(0)
        for link, target in links.items():
            link.symlink_to(target)
        for tool, roots in (("claude", (".claude/rules", ".claude/agents")), ("codex", (".agents/skills/demo",))):
            with self.subTest(tool=tool):
                grants = self.capture(tool)
                self.assertCountEqual(grants.mounts, [self.mount(root, "directory") for root in roots])
        for link, target in links.items():
            self.assertEqual(os.readlink(link), target)
        before = self.capture("claude")
        (rules / "local").unlink()
        (rules / "local").symlink_to("elsewhere")
        self.assertEqual(self.capture("claude"), before)

    def test_directory_grants_check_only_the_selected_subtrees_and_never_follow_links(self):
        secret = self.create_file(".ssh/private")
        secret.write_text("do not expose")
        self.create_file(".claude/skills/ok/SKILL.md")
        self.create_file(".claude/skills/review/SKILL.md")
        target = self.create_file(".claude/skills/review/lib/private-marker")
        target.unlink()
        target.symlink_to(secret.parent)
        with self.forbid_listing(secret.parent):
            self.assertCountEqual(self.capture("claude").mounts, [
                self.mount(".claude/skills/ok", "directory"), self.mount(".claude/skills/review", "directory"),
            ])
        with self.subTest("foreign link"), simulate_owner(Mock(stat=target.lstat), os.getuid() + 1):
            self.assertEqual(self.capture("claude", claude={"skills": ["ok"]}).mounts,
                             (self.mount(".claude/skills/ok", "directory"),))
            with self.assertRaises(ValueError) as error:
                self.capture("claude")
            self.assertNotIn("private-marker", str(error.exception))
            self.assertNotIn("do not expose", str(error.exception))
        target.unlink()
        os.mkfifo(target)
        with self.subTest("special file"), self.assertRaises(ValueError):
            self.capture("claude")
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

    def test_linked_sources_cannot_cross_or_contain_enabled_project_history(self):
        key = "".join(c if c.isalnum() else "-" for c in str(self.workspace))
        bucket = self.create_file(f".claude/projects/{key}/history").parent
        self.create_file(".claude/projects/hosts")
        known = self.home / ".ssh/known_hosts"
        known.parent.mkdir()
        for link, target in ((known, bucket / "history"), (known, bucket / "../hosts"),
                             (self.home / ".claude/skills", bucket), (self.home / ".claude/rules", bucket.parent)):
            link.symlink_to(target)
            with self.subTest(link=link, target=target):
                self.capture("claude", claude={"sessions": False})
                with self.assertRaisesRegex(ValueError, "claude.sessions|project history"):
                    self.capture("claude", claude={"sessions": True})
            link.unlink()
        self.assertEqual([mount.kind for mount in self.capture("claude", claude={"sessions": True}).mounts],
                         ["transcripts"])

    def test_unsafe_share_cannot_create_writable_history_inside_its_target(self):
        projects = self.home / ".claude/projects"
        projects.mkdir(parents=True)
        (projects.parent / "rules").symlink_to(projects)
        with self.assertRaisesRegex(ValueError, "project history"):
            self.capture("claude", claude={"sessions": True})
        self.assertEqual(list(projects.iterdir()), [])

    def test_linked_directory_cannot_surround_the_workspace_or_use_it_for_skill_discovery(self):
        root = self.create_file("store/workspace/file").parents[1]
        link = self.home / ".claude/rules"
        link.parent.mkdir()
        link.symlink_to(root)
        with self.assertRaisesRegex(ValueError, "workspace"):
            capture_shares({}, ["claude"], root / "workspace", use_config=True)
        link.unlink()
        (link.parent / "skills").symlink_to(root / "workspace")
        with self.forbid_listing(root / "workspace"), self.assertRaisesRegex(ValueError, "workspace"):
            capture_shares({}, ["claude"], root / "workspace", use_config=True)

    def test_writable_workspace_is_not_an_input_to_skill_discovery(self):
        directory = self.create_file(".agents/skills/demo/SKILL.md").parents[1]
        with self.forbid_listing(directory, directory / "demo"), self.assertRaisesRegex(ValueError, "workspace"):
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

    def test_link_and_physical_target_are_rechecked_after_directory_inspection(self):
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        self.create_file(".claude/rules/rule.md")
        target = self.create_file("files/private-marker")
        other = self.create_file("files/other")
        list_directory = os.listdir
        for change in ("redirect", "replace", "permissions"):
            link.symlink_to(target)

            def substitute(directory):
                if change == "redirect":
                    link.unlink()
                    link.symlink_to(other)
                elif change == "replace":
                    target.rename(self.home / "old")
                    target.touch()
                else:
                    target.chmod(0o666)
                return list_directory(directory)

            with self.subTest(change=change), patch("os.listdir", substitute):
                with self.assertRaisesRegex(ValueError, "known_hosts") as error:
                    self.capture("claude")
                self.assertNotIn(target.name, str(error.exception))
            link.unlink()
            target.chmod(0o600)

    def test_link_lost_during_resolution_is_not_an_absent_default(self):
        link = self.home / ".ssh/known_hosts"
        link.parent.mkdir()
        link.symlink_to(self.create_file("files/private-marker"))
        read_link = os.readlink

        def remove(path):
            link.unlink()
            return read_link(path)

        with patch("os.readlink", remove), self.assertRaisesRegex(ValueError, "known_hosts"):
            self.capture()

    def test_linked_skill_root_cannot_redirect_selection_after_discovery(self):
        for directory in ("original", "other"):
            self.create_file(f"{directory}/demo/SKILL.md")
        root = self.home / ".agents/skills"
        root.parent.mkdir()
        root.symlink_to("../original")
        list_directory = os.listdir

        def redirect(directory):
            names = list_directory(directory)
            if os.readlink(root) == "../original":
                root.unlink()
                root.symlink_to("../other")
            return names

        with patch("os.listdir", redirect), self.assertRaises(ValueError):
            self.capture("codex")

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

    def test_a_replaced_parent_cannot_redirect_tree_inspection_into_the_workspace(self):
        parent = self.create_file("files/rules/rule").parents[1]
        (self.workspace / "rules").mkdir()
        link = self.home / ".claude/rules"
        link.parent.mkdir()
        link.symlink_to(parent / "rules")
        original = (parent / "rules").stat()
        read_stat = os.stat

        def redirect(*args, **kwargs):
            info = read_stat(*args, **kwargs)
            if os.path.samestat(original, info):
                parent.rename(self.home / "old")
                parent.symlink_to(self.workspace)
            return info

        with (
            self.forbid_listing(self.workspace, self.workspace / "rules"), patch("os.stat", redirect),
            self.assertRaisesRegex(ValueError, "rules"),
        ):
            self.capture("claude")
        self.assertTrue(parent.is_symlink())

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
        defaults = {"ssh": {"forward_agent": True}, "claude": {"settings": True}, "share": ["~/missing"]}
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
