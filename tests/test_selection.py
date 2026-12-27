from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
from unittest.mock import patch

import yaml

from sbx.settings import NetworkRequest, parse_defaults
from fixtures import CA, OTHER_CA, simulate_owner
from test_build import UBUNTU
from test_launch import LaunchCase
from test_trust import TrustCase


class SelectionTests(LaunchCase, TrustCase):
    def setUp(self):
        super().setUp()
        self.config = self.home / ".sbx/config.yaml"

    def write_config(self, text):
        self.config.write_text(text)
        self.config.chmod(0o600)

    def test_help_explains_defaults_even_if_config_is_broken(self):
        self.write_config("private-marker: [")
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("private-marker: [")
        self.enterContext(chdir(self.workspace))
        for args in [("--help",), ("build", "--help")]:
            with self.subTest(args=args), redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as help_exit:
                    self.launch(*args)
                self.assertEqual(help_exit.exception.code, 0)
                for term in ("--no-config", "~/.sbx/config.yaml", "default_image", "trust_host_cas", "pinned", "recipes"):
                    self.assertIn(term, output.getvalue())
                if args[0] == "build":
                    self.assertRegex(" ".join(output.getvalue().split()),
                                     r"(?i)\b(?:skips?|ignores?|not (?:read|use|apply)) (?:the )?workspace\b")
                self.assertNotIn("private-marker", output.getvalue())
        self.assertEqual(self.calls, [])

    def test_legacy_config_requires_manual_migration_even_with_yaml_or_cli_overrides(self):
        legacy = self.home / ".sbx/config.toml"
        legacy.write_text('default_image = "private-marker"')
        for has_yaml in (False, True):
            if has_yaml:
                self.write_config("default_image: codex")
            for args in [("build", "ubuntu"), ("-e", "ubuntu", "-w", self.workspace)]:
                with self.subTest(has_yaml=has_yaml, args=args), redirect_stderr(io.StringIO()) as errors:
                    with self.assertRaises(SystemExit):
                        self.launch(*args)
                    for term in ("config.toml", "config.yaml", "migrate", "manually"):
                        self.assertIn(term, errors.getvalue())
                    self.assertNotIn("private-marker", errors.getvalue())
                    self.assertEqual(legacy.read_text(), 'default_image = "private-marker"')
                    if has_yaml:
                        self.assertEqual(self.config.read_text(), "default_image: codex")
                    else:
                        self.assertFalse(self.config.exists())
        self.assertEqual(self.calls, [])

    def test_no_config_ignores_defaults_and_preserves_an_explicit_image(self):
        self.write_config("default_image: claude")
        self.assertEqual(self.launch("-e", "-w", self.workspace, "--no-config"), 37)
        self.write_config("private-marker: [")
        self.assertEqual(self.launch("--no-config", "-e", "codex", "-w", self.workspace), 37)
        self.assertEqual(self.commands, [["/bin/bash"], ["codex"]])
        self.assertEqual([ref for _, ref in self.tags], [UBUNTU, "sbx/codex:latest"])

    def test_false_or_bypass_skips_export_and_empty_host_keeps_the_ordinary_image(self):
        self.write_config("trust_host_cas: false")
        self.host_cas = b"private-marker"
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.build("codex", "--no-config"), 0)
        self.assertEqual(self.exports, 0)
        self.write_config("trust_host_cas: true")
        self.host_cas = b""
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertGreater(self.exports, 0)
        self.assertEqual(len(self.builds), 3)
        self.assertEqual([target for _, target in self.tags], [UBUNTU, "sbx/codex:latest", UBUNTU])

    def test_bypassed_missing_user_image_suggests_a_build_that_preserves_the_bypass(self):
        self.write_config("private-marker: [")
        for flags in ((), ("--ephemeral",)):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit):
                    self.launch("--no-config", *flags, "dev", "-w", self.workspace)
                self.assertIn("`sbx build dev --no-config`", errors.getvalue())
                self.assertNotIn("trust_host_cas", errors.getvalue())
        self.assertEqual(self.exports, 0)
        self.assertEqual(self.calls, [])

    def test_no_config_skips_yaml_and_legacy_defaults_for_build(self):
        self.write_config("private-marker: [")
        self.assertEqual(self.build("ubuntu", "--no-config"), 0)
        (self.home / ".sbx/config.toml").write_text('default_profile = "company"')
        self.assertEqual(self.build("--no-config", "codex"), 0)
        self.assertEqual([ref for _, ref in self.tags], [UBUNTU, "sbx/codex:latest"])
        self.assertEqual(len(self.builds), 2)

    def test_disposable_default_image_yields_to_an_explicit_image(self):
        self.expected_downloads["sbx/codex"] = CA
        self.write_config("default_image: codex")
        self.assertEqual(self.launch("-w", self.workspace, "--ephemeral"), 37)
        self.variant_parent = UBUNTU
        self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 37)
        self.assertEqual(self.commands, [["codex"], ["/bin/bash"]])

    def test_short_ephemeral_keeps_host_trust_with_an_explicit_or_default_image(self):
        self.expected_downloads["sbx/codex"] = CA
        self.assertEqual(self.launch("-e", "codex", "-w", self.workspace), 37)
        self.write_config("default_image: codex")
        self.assertEqual(self.launch("-w", self.workspace, "-e"), 37)
        self.assertEqual(list(self.contexts[-1][1].values()), [CA])
        variant = self.builds[-1][0]
        self.assertEqual([stage for _, _, stage in self.created], [variant, variant])
        self.assertEqual(self.commands, [["codex"], ["codex"]])
        self.assertEqual(self.deleted, [name for name, _, _ in self.created])

    def test_build_applies_host_trust_only_to_requested_final_image(self):
        self.host_cas = CA
        self.write_config("default_image: other")
        self.expected_downloads["sbx/claude"] = CA
        self.assertEqual(self.build("claude"), 0)
        (base, _), (agent, _), (_, recipe) = self.builds
        self.assertEqual(self.tags, [(base, UBUNTU), (agent, "sbx/claude:latest")])
        self.assertEqual([list(files.values()) for _, files in self.contexts], [[], [], [CA]])
        self.assertEqual(recipe.splitlines()[0], f"FROM {agent}".encode())
        self.assertEqual(self.build("--no-config", "claude"), 0)
        self.assertEqual(len(self.builds), 4)
        self.assertEqual(self.tags[-1], (self.builds[-1][0], "sbx/claude:latest"))

    def test_project_can_disable_host_trust_for_launch_but_not_explicit_build(self):
        self.write_config("trust_host_cas: true")
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("trust_host_cas: false")
        with chdir(self.workspace):
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(list(self.contexts[-1][1].values()), [CA])
        self.assertEqual(self.launch("-e", "-w", self.workspace), 37)
        self.assertEqual(self.created[0][2], self.builds[0][0])

    def test_launch_host_trust_with_and_without_default_image(self):
        self.assertEqual(self.launch("--ephemeral", "-w", self.workspace), 37)
        self.write_config("default_image: claude")
        self.expected_downloads["sbx/claude"] = CA
        self.assertEqual(self.launch("-w", self.workspace, "--ephemeral"), 37)
        self.write_config("default_image: claude\ntrust_host_cas: false")
        self.assertEqual(self.launch("--ephemeral", "-w", self.workspace), 37)
        (_, _), (trusted_base, _), (agent, _), (trusted_agent, _) = self.builds
        self.assertEqual([stage for _, _, stage in self.created], [trusted_base, trusted_agent, agent])

    def test_missing_default_image_fails_before_runtime_unless_overridden(self):
        self.write_config("default_image: missing")
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.launch("--ephemeral", "-w", self.workspace)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 37)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(self.created[0][2], self.builds[1][0])

    def assert_invalid_config(self):
        self.calls.clear()
        for args in [("build", "ubuntu"), ("--ephemeral", "ubuntu", "-w", self.workspace)]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit):
                    self.launch(*args)
                self.assertIn("config.yaml", errors.getvalue())
                self.assertNotIn("private-marker", errors.getvalue())
        self.assertEqual(self.calls, [])

    def test_malformed_config_is_never_ignored_or_echoed(self):
        for data in (
            b"private-marker: [", b"private-marker: '\xff'", b'default_image = "ubuntu"',
            b"default_image: ubuntu\n---\ndefault_image: codex", b"[" * 2000,
        ):
            with self.subTest(data=data):
                self.config.write_bytes(data)
                self.config.chmod(0o600)
                self.assert_invalid_config()

    def test_only_valid_image_names_are_settings_even_with_cli_overrides(self):
        for text in (
            'default_profile = "company"', 'default_profile: company', 'private-marker: ubuntu',
            '[private-marker]', 'null', 'default_image: 1', 'default_image: false', 'default_image: null',
            'default_image: [codex]', 'default_image: {}', 'default_image: "../private-marker"',
            'default_image: ls', 'default_image: sbx-private-marker', 'default_image: ""',
            'default_image: ubuntu\n"default_image": codex',
        ):
            with self.subTest(text=text):
                self.write_config(text)
                self.assert_invalid_config()

    def test_build_accepts_share_settings_without_requiring_launch_sources(self):
        self.write_config("trust_host_cas: false\nssh: {known_hosts: true, forward_agent: true}\n"
                          "claude: {sessions: true, settings: true, skills: [review]}\n"
                          "codex: {instructions: true, skills: ['*']}")
        self.assertEqual(self.build("claude"), 0)
        self.assertFalse((self.home / ".claude").exists())
        self.assertNotIn("review", str(self.builder_calls))

    def test_invalid_share_settings_block_build_and_launch_even_for_other_tools(self):
        for text in ("ssh: {forward_agent: 1}", "ssh: {identity: private-marker}",
                     "claude: {sessions: null}", "claude: {skills: ['*', review]}",
                     "codex: {settings: true}", "codex: {skills: [review, REVIEW]}"):
            with self.subTest(text=text):
                self.write_config(text)
                self.assert_invalid_config()

    def test_build_validates_but_does_not_import_session_environment(self):
        os.environ.pop("MISSING_IMPORT", None)
        self.write_config("trust_host_cas: false\nenv: [MISSING_IMPORT, API_TOKEN, MODE=private-marker, EMPTY=]")
        with patch("subprocess.run", wraps=self.container) as run:
            self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(len(self.builder_calls), 1)
        for value in ("private-marker", "MISSING_IMPORT", "test-token"):
            self.assertNotIn(value, str((run.call_args_list, self.contexts, self.builds)))

    def test_invalid_session_environment(self):
        for env in (
            "null", "false", "{}", "TOKEN", "[null]", "[true]", "[2]", "[[]]", "[{TOKEN: private-marker}]",
            "['']", "[=private-marker]", "[2BAD]", "[BAD-NAME=private-marker]", "['KEY =value']", "[é]",
            "[PATH]", "[HOME=private-marker]", "[SSH_AUTH_SOCK]", "[SBX_EXEC_test=]", "[BASH_ENV]", "[RANDOM]",
            r'["KEY=private-marker\0"]', r'["KEY=private-marker\ud800"]',
            "[KEY, KEY]", "[KEY=private-marker, KEY]", "[KEY, KEY=]", "[KEY=, KEY=private-marker]",
        ):
            with self.subTest(env=env):
                with self.assertRaises(ValueError) as error:
                    parse_defaults(f"env: {env}".encode())
                self.assertNotIn("private-marker", str(error.exception))
        for text in ("env: [TOKEN, TOKEN=private-marker]", "env: []\nenv: []", "secrets: [private-marker]"):
            self.write_config(text)
            self.assert_invalid_config()

    def test_build_validates_but_does_not_capture_git(self):
        for git in ("{}", "{user: {name: private-marker, email: user@example.invalid}}"):
            with self.subTest(git=git), patch("subprocess.run", wraps=self.container) as run:
                self.write_config(f"trust_host_cas: false\ngit: {git}\nenv: []")
                self.assertEqual(self.build("ubuntu"), 0)
                self.assertNotIn("git", [call.args[0][0] for call in run.call_args_list])
                self.assertNotIn("private-marker", str((run.call_args_list, self.contexts, self.builds)))

    def test_invalid_git_settings(self):
        for git in (
            "null", "false", "[]", "private-marker", "{name: private-marker}", "{user: null}", "{user: {}}",
            "{user: {name: private-marker}}", "{user: {name: private-marker, email: 42}}",
            "{user: {name: '  ', email: private-marker}}", "{user: {name: a, email: b, extra: private-marker}}",
            "{user: {name: a, email: b}, extra: private-marker}",
            "{user: {name: private-marker, name: b, email: c}}",
            "{user: {name: a, email: b}, user: {name: private-marker, email: c}}",
        ):
            with self.subTest(git=git):
                self.write_config(f"git: {git}")
                self.assert_invalid_config()

    def test_network_policy_build_uses_the_ordinary_builder_protocol(self):
        self.write_config("trust_host_cas: false\nnetwork: {default: deny, rules: [{allow: '10.2.3.4'}], "
                          "forward: [1024], reverse: [65535]}")
        self.assertEqual(self.build("ubuntu"), 0)
        self.assertEqual(len(self.builder_calls), 1)
        self.assertNotIn("10.2.3.4", str(self.builder_calls))

    def test_network_policy_ports_require_lists_of_unprivileged_decimal_integers(self):
        for direction in ("forward", "reverse"):
            for value in ("[]", "[1024, 65535, 1024]"):
                parse_defaults(f"network: {{{direction}: {value}}}".encode())
            for value in (
                "null", "false", "{}", "3000", "[null]", "[true]", "['3000']", "[3000.0]", "[1024:1]",
                "[1023]", "[65536]", "[01024]", "[0x1000]", "[3000, -1]", "['127.0.0.1:3000']",
            ):
                with self.subTest(direction=direction, value=value), self.assertRaises(ValueError):
                    parse_defaults(f"network: {{{direction}: {value}}}".encode())

    def test_network_policy_fields_require_a_mapping_and_allow_or_deny_default(self):
        for policy in (
            "null", "false", "[]", "allow", "{rule: []}", "{default: allow, default: deny}",
            "{default: null}", "{default: true}", "{default: []}", "{default: DENY}", "{default: block}",
        ):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                parse_defaults(f"network: {policy}".encode())

    def test_network_policy_rules_require_a_list_of_single_actions(self):
        for rules in (
            "null", "false", "{}", "deny", "[null]", "[{}]", "[10.1.2.3]", "[{block: 10.1.2.3}]",
            "[{allow: 10.1.2.3, allow: 10.2.3.4}]", "[{allow: 10.1.2.3, deny: 10.2.3.4}]",
            "[{allow: 10.1.2.3, methods: [GET]}]", "[{allow: 10.1.2.3, paths: [/api]}]",
            "[{deny: 10.1.2.3, port: 443}]",
        ):
            with self.subTest(rules=rules), self.assertRaises(ValueError):
                parse_defaults(f"network:\n  rules: {rules}".encode())

    def test_network_policy_targets_require_an_exact_ipv4_string(self):
        for target in (
            "null", "true", "167772161", "[10.1.2.3]", "{ip: 10.1.2.3}", "''", "api.example.com", "'*.example.com'",
            "https://10.1.2.3/", "10.1.2.3:443", "10.1.2.3/api", "10.1.2.0/24", "' 10.1.2.3'", "10.1.2.03",
            "10.1.2.256", "'2001:db8::1'", "'::ffff:10.1.2.3'",
        ):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "IPv4"):
                parse_defaults(f"network:\n  rules:\n    - deny: {target}".encode())
        self.write_config("network: {rules: [{allow: private-marker.example}]}")
        self.assert_invalid_config()
        self.assertEqual(self.exports, 0)

    def test_network_policy_unreachable_destinations_are_not_rules(self):
        for target in (
            "0.0.0.0", "0.1.2.3", "127.1.2.3", "169.254.1.2", "224.0.0.1", "239.255.255.255",
            "255.255.255.255", "192.168.127.0", "192.168.127.2", "192.168.127.255",
        ):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "unreachable"):
                parse_defaults(f"network: {{rules: [{{allow: '{target}'}}]}}".encode())

    def test_network_policy_shadowed_targets_are_invalid_even_across_actions(self):
        for action in ("allow", "deny"):
            data = f"network:\n  rules:\n    - allow: 10.2.3.4\n    - {action}: '10.2.3.4'"
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "rule 2"):
                parse_defaults(data.encode())

    def test_network_policy_size_counts_reverse_but_not_forward_ports(self):
        # Each five-digit port takes six bytes with a delimiter on the gateway wire.
        ports = list(range(10000, 21000))
        self.assertIsNone(NetworkRequest(None, ports, []).gateway_policy())
        with self.assertRaisesRegex(ValueError, "64 KiB"):
            NetworkRequest(None, [], ports).gateway_policy()

    def test_network_policy_size_is_limited_after_json_encoding(self):
        rules = "".join(f" - deny: 10.0.{i // 256}.{i % 256}\n" for i in range(3072))
        self.write_config("network:\n rules:\n" + rules)
        self.assertLess(self.config.stat().st_size, 64 * 1024)
        self.assert_invalid_config()

    def test_host_trust_requires_a_boolean_even_with_an_explicit_image(self):
        for text in ('"false"', '0', '1', 'null', '[]', '{}', 'yes', 'OFF', 'True', 'private-marker'):
            with self.subTest(text=text):
                self.write_config(f"trust_host_cas: {text}")
                self.assert_invalid_config()
        for value in ("true", "false"):
            self.write_config(f"default_image: codex\ntrust_host_cas: {value}")
            self.assertEqual(self.build("ubuntu"), 0)

    def test_tags_and_aliases_cannot_change_the_interpretation_of_defaults(self):
        for text in (
            "default_image: !!str codex", "!!str default_image: codex", "!!map {default_image: ubuntu}",
            "default_image: ! codex", "default_image: !!str []", "default_image: !private-marker codex",
            "default_image: &name codex", "&name default_image: *name", "&root {default_image: *root}",
        ):
            with self.subTest(text=text):
                self.write_config(text)
                self.assert_invalid_config()

    def test_config_is_limited_to_64_kib_even_for_comments(self):
        self.expected_downloads["sbx/codex"] = CA
        data = "default_image: codex\n#".ljust(64 * 1024, "x")
        self.write_config(data)
        self.assertEqual(self.launch("-e", "-w", self.workspace), 37)
        self.assertEqual(self.commands, [["codex"]])
        self.write_config(data + "x")
        self.assert_invalid_config()

    def test_config_requires_private_ownership_and_regular_unlinked_input(self):
        self.config.touch()
        for mode in (0o620, 0o602, 0o640, 0o604, 0o644, 0o611):
            with self.subTest(mode=mode):
                self.config.chmod(mode)
                self.assert_invalid_config()
        self.config.chmod(0o600)
        with simulate_owner(self.config, os.getuid()):
            self.assertEqual(self.launch("build", "ubuntu"), 0)
            self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 37)
        for path in (self.config.parent, self.config):
            with self.subTest("foreign owner", path=path), simulate_owner(path, os.getuid() + 1):
                self.assert_invalid_config()
        target = self.home / "other"
        self.config.rename(target)
        with self.subTest("hard link"):
            self.config.hardlink_to(target)
            self.assert_invalid_config()
        self.config.unlink()
        with self.subTest("symlink"):
            self.config.symlink_to(target)
            self.assert_invalid_config()
        with self.subTest("dangling symlink"):
            target.unlink()
            self.assert_invalid_config()
        self.config.unlink()
        self.config.mkdir()
        descriptors = set(os.listdir("/dev/fd"))
        self.assert_invalid_config()
        self.assertEqual(set(os.listdir("/dev/fd")), descriptors)

    def test_replacement_while_opening_config_rejects_even_valid_new_yaml(self):
        original_open = os.open

        def replace_before_open(path, flags, *args, **kwargs):
            if os.path.basename(path) == "config.yaml":
                replacement = self.home / "replacement"
                replacement.write_text("default_image: codex")
                replacement.chmod(0o600)
                replacement.replace(self.config)
            return original_open(path, flags, *args, **kwargs)

        self.write_config("")
        with patch("os.open", side_effect=replace_before_open):
            self.assert_invalid_config()
        self.assertEqual(self.config.read_text(), "default_image: codex")

    def test_changes_during_config_capture_are_not_treated_as_missing_defaults(self):
        load = yaml.load

        def change_during_parse(*args, **kwargs):
            defaults = load(*args, **kwargs)
            if replace:
                self.config.unlink()
                self.config.touch(mode=0o600)
            with self.config.open("a") as changed:
                changed.write("# changed\n")
            return defaults

        self.write_config("")
        for replace in (False, True):
            with self.subTest(replace=replace), patch("yaml.load", side_effect=change_during_parse):
                self.assert_invalid_config()

    def test_first_startup_can_create_state_while_another_reads_missing_config(self):
        original_stat = os.fstat
        private = self.config.parent.stat()
        created = False

        def concurrent_startup(fd):
            nonlocal created
            info = original_stat(fd)
            if os.path.samestat(info, private) and not self.state.exists():
                self.state.mkdir(mode=0o700)
                created = True
            return info

        with patch("os.fstat", side_effect=concurrent_startup):
            self.assertEqual(self.launch("--ephemeral", "ubuntu", "-w", self.workspace), 37)
        self.assertTrue(created)

    def test_workspace_option_after_launch_flags_keeps_the_literal_directory(self):
        with chdir(self.home):
            for name in ("--no-config", "--help", "ls"):
                (self.home / name).symlink_to(self.workspace)
                for args in [(), ("ubuntu",)]:
                    with self.subTest(name=name, args=args):
                        self.assertEqual(self.launch(*args, "--ephemeral", f"--workspace={name}"), 37)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual([stage for _, _, stage in self.created], [self.builds[-1][0]] * 6)

    def assert_user_variant_required(self):
        count = len(self.builds)
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            self.launch("--ephemeral", "dev", "-w", self.workspace)
        self.assertIn("`sbx build dev`", error.getvalue())
        self.assertEqual(len(self.builds), count)
        self.assertEqual(self.created, [])

    def test_user_variant_never_builds_on_launch_and_gives_the_matching_command(self):
        self.write_recipe("dev")
        self.assert_user_variant_required()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.build("dev", "--no-config"), 0)
        self.assert_user_variant_required()

    def test_missing_user_variant_explains_why_workspace_trust_alone_is_not_enough(self):
        self.write_recipe("dev")
        self.write_config("trust_host_cas: false")
        project = self.workspace / ".sbx/config.yaml"
        project.parent.mkdir()
        project.write_text("trust_host_cas: true")
        self.enterContext(chdir(self.workspace))

        for has_base in (False, True):
            if has_base:
                self.assertEqual(self.build("dev"), 0)
            with self.subTest(has_base=has_base), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit):
                    self.launch("-e", "dev")
                message = " ".join(errors.getvalue().replace("`", "").split())
                self.assertIn("sbx build dev", message)
                self.assertIn("host CA", message)
                enable_trust = r"(?:enable trust_host_cas|(?:set )?trust_host_cas(?::| to) true)"
                mac_config = r"~/\.sbx/config\.yaml\b"
                self.assertRegex(message, rf"(?i)\b{enable_trust} (?:in|to) {mac_config}|"
                                          rf"\bin {mac_config},? {enable_trust}\b")
                self.assertRegex(message, r"(?i)\bbuilds?(?: dev)?(?:[.,;:] (?:this command|it|which))? "
                                          r"(?:ignores?|skips?|(?:do|does)(?: not|n't) (?:read|use|apply)) "
                                          r"(?:the )?workspace\b")

        self.write_config("trust_host_cas: true")
        self.assertEqual(self.build("dev"), 0)
        self.assertEqual(self.launch("-e", "dev"), 37)

    def test_user_variant_requires_the_current_base_and_trust_but_not_the_recipe(self):
        recipe = self.write_recipe("dev")
        self.assertEqual(self.build("dev"), 0)
        self.host_cas = OTHER_CA
        self.assert_user_variant_required()
        self.host_cas = CA
        self.assertEqual(self.build("dev", "--no-config"), 0)
        self.assert_user_variant_required()
        self.assertEqual(self.build("dev"), 0)
        variant = self.builds[-1][0]
        recipe.unlink()
        self.assertEqual(self.launch("--ephemeral", "dev", "-w", self.workspace), 37)
        self.assertEqual(len(self.builds), 5)
        self.assertEqual(self.created[0][2], variant)
        self.assertEqual(self.commands, [["/bin/bash"]])

    def test_packaged_agent_reuses_only_the_matching_variant(self):
        self.expected_downloads["sbx/codex"] = CA
        self.assertEqual(self.launch("codex", "-w", self.workspace, "--ephemeral"), 37)
        self.assertEqual(self.launch("codex", "--ephemeral", "-w", self.workspace), 37)
        self.host_cas = OTHER_CA
        self.assertEqual(self.launch("codex", "--ephemeral", "-w", self.workspace), 37)
        self.assertEqual(self.launch("--ephemeral", "--no-config", "codex", "-w", self.workspace), 37)
        (ubuntu, _), (codex, _), (first, _), (second, _) = self.builds
        self.assertEqual(self.tags, [(ubuntu, UBUNTU), (codex, "sbx/codex:latest")])
        self.assertEqual([list(files.values()) for _, files in self.contexts], [[], [], [CA], [OTHER_CA]])
        self.assertEqual([stage for _, _, stage in self.created], [first, first, second, codex])
        self.assertEqual(self.commands, [["codex"]] * 4)

    def test_helper_failure_stops_launch_before_runtime_unless_trust_is_off(self):
        self.host_cas = b"private-marker"
        with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
            self.launch("-e", "-w", self.workspace)
        self.assertIn("host CA", error.getvalue())
        self.assertNotIn("private-marker", error.getvalue())
        self.assertEqual(self.calls, [])
        self.write_config("trust_host_cas: false")
        self.assertEqual(self.launch("-e", "-w", self.workspace), 37)
        self.assertEqual(self.launch("--no-config", "-e", "-w", self.workspace), 37)
        self.assertEqual(self.exports, 1)

    def test_host_trust_must_still_match_at_admission(self):
        for initial, changed in ((CA, OTHER_CA), (CA, b""), (CA, b"private-marker"), (b"", CA)):
            self.host_cas = initial
            self.on_create = lambda instance: setattr(self, "host_cas", changed)
            with self.subTest(size=len(changed)), redirect_stderr(io.StringIO()) as errors:
                with self.assertRaises(SystemExit) as failure:
                    self.launch("--ephemeral", "-w", self.workspace)
                message = errors.getvalue() + str(failure.exception)
                self.assertIn("host CA", message)
                self.assertNotIn("private-marker", message)
        self.assertEqual(len(self.created), 4)
        self.assertEqual(self.started, [])
        self.assertEqual(self.deleted, [name for name, *_ in self.created])

    def test_gateway_loss_during_final_host_ca_check_blocks_the_command(self):
        def disconnect(command, **options):
            if command[1] == "host-cas" and hasattr(self, "helper"):
                self.helper.kill()
                self.helper.wait(timeout=2)
            return self.container(command, **options)

        with patch("subprocess.run", side_effect=disconnect), self.assertRaisesRegex(SystemExit, "network"):
            self.launch("--ephemeral", "-w", self.workspace)
        self.assertEqual(self.commands, [])
        self.assertEqual(self.deleted, [self.created[0][0]])

    def test_disposable_trust_drift_during_boot_blocks_the_command(self):
        self.on_boot = lambda instance: setattr(self, "host_cas", OTHER_CA)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()) as error:
            self.launch("--ephemeral", "-w", self.workspace)
        self.assertIn("host CA", error.getvalue())
        self.assertEqual(self.commands, [])
        self.assertEqual(self.deleted, [self.created[0][0]])

    def test_changed_variant_manifest_blocks_attach_and_cannot_be_reused_or_rebuilt(self):
        def replace_manifest(instance):
            stage = self.created[-1][2]
            self.images[stage]["variants"][0]["digest"] = "sha256:" + "c" * 64

        self.on_create = replace_manifest
        for _ in range(2):
            with self.assertRaises(SystemExit):
                self.launch("--ephemeral", "-w", self.workspace)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.started, [])
        self.assertEqual(self.deleted, [self.created[0][0]])

    def test_lost_variant_binding_during_create_blocks_attach_and_cleans_up(self):
        def lose_binding(instance):
            stage = self.created[-1][2]
            record, = [path for path in self.state.glob("*.json") if stage in path.read_text()]
            record.unlink()

        self.on_create = lose_binding
        self.expected_downloads["sbx/codex"] = CA
        with self.assertRaises(SystemExit):
            self.launch("--ephemeral", "codex", "-w", self.workspace)
        self.assertEqual(self.started, [])
        self.assertEqual(self.deleted, [self.created[0][0]])

    def test_default_trust_prepares_and_runs_a_managed_ubuntu_variant(self):
        self.assertEqual(self.launch("--ephemeral", "-w", self.workspace), 37)
        (base, _), (variant, recipe) = self.builds
        self.assertEqual(self.tags, [(base, UBUNTU)])
        self.assertEqual(recipe.splitlines()[0], f"FROM {base}".encode())
        self.assertEqual(list(self.contexts[-1][1].values()), [CA])
        self.assertEqual(self.created[0][2], variant)
        self.assertEqual(self.commands, [["/bin/bash"]])
        self.assertEqual(self.started, [self.created[0][0]])
