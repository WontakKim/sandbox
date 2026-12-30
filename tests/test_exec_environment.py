import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from sbx.runtime import process


class ExecEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, clear=True, HOST_ONLY="private"))

    def test_invalid_names_never_reach_bash(self):
        for key in (None, "", "2BAD", "BAD-NAME", "x=y", "A[0]", "é", "A\n"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                process.prepare_command(["true"], environment={key: "value"})
        process.validate_environment_name("_api_key2")
        with self.assertRaises(ValueError):
            process.validate_environment_name("bad key")

    def test_runtime_and_special_shell_variables_are_reserved(self):
        for key in ("HOME", "PATH", "SSH_AUTH_SOCK", "SBX_EXEC_1", "SBX_PRIVATE", "BASH_ENV", "BASHOPTS",
                    "SHELLOPTS", "IFS", "UID", "PPID", "RANDOM", "SECONDS", "SHLVL", "GROUPS", "_", "OPTIND"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "reserved"):
                process.validate_environment_name(key)

    def test_invalid_values_fail_early_without_disclosing_data(self):
        for value in (False, 3, "synthetic\x00token", "synthetic\udcff"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as error:
                    process.prepare_command(["true"], environment={"TOKEN": value})
                self.assertNotIn("synthetic", str(error.exception))
        with self.assertRaises(ValueError):
            process.validate_environment({"TOKEN": None})

    def test_interactive_process_gets_terminal_colors_without_host_variables(self):
        with (patch.dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor", LANG="host-only"),
              patch("os.isatty", return_value=True)):
            command, carriers = process.prepare_command(["/usr/bin/printenv"])
        entries = subprocess.check_output(command, env=carriers, text=True).splitlines()
        self.assertIn("TERM=xterm-256color", entries)
        self.assertFalse(any(entry.startswith(("HOST_ONLY=", "COLORTERM=", "LANG=")) for entry in entries))

    def test_interactive_process_replaces_runtime_terminal_unless_configured(self):
        for environment, expected in (({}, "xterm-256color"), ({"TERM": "vt100"}, "vt100"), ({"TERM": ""}, "")):
            with (self.subTest(environment=environment), patch.dict(os.environ, TERM="screen-256color"),
                  patch("os.isatty", return_value=True)):
                guest, carriers = process.prepare_command(["/usr/bin/printenv", "TERM"], environment=environment)
                output = subprocess.check_output(guest, env={"TERM": "xterm", **carriers}, text=True)
                self.assertEqual(output, expected + "\n")

    def test_redirected_streams_or_plain_host_preserve_runtime_terminal(self):
        cases = (
            ({"TERM": "xterm-256color"}, 0),
            ({"TERM": "xterm-256color"}, 1),
            ({"TERM": "xterm-256color", "NO_COLOR": ""}, None),
            ({"TERM": "dumb"}, None),
            ({"TERM": ""}, None),
            ({}, None),
        )
        for host, redirected in cases:
            with (self.subTest(host=host, redirected=redirected), patch.dict(os.environ, host),
                  patch("os.isatty", side_effect=lambda fd: fd != redirected)):
                command, carriers = process.prepare_command(["/usr/bin/printenv", "TERM"])
                output = subprocess.check_output(command, env={"TERM": "xterm", **carriers}, text=True)
                self.assertEqual(output, "xterm\n")

    def test_configured_no_color_preserves_runtime_terminal(self):
        with patch.dict(os.environ, TERM="xterm-256color"), patch("os.isatty", return_value=True):
            command, carriers = process.prepare_command(["/usr/bin/printenv"], environment={"NO_COLOR": "1"})
        entries = subprocess.check_output(command, env={"TERM": "vt100", **carriers}, text=True).splitlines()
        self.assertIn("NO_COLOR=1", entries)
        self.assertIn("TERM=vt100", entries)

    def test_no_grants_preserve_the_image_command(self):
        for environment in (None, {}):
            with self.subTest(environment=environment):
                guest, carriers = process.prepare_command(["/bin/bash"], environment=environment)
                self.assertEqual(guest, ["/bin/bash"])
                self.assertEqual(carriers, {})

    def test_explicit_value_replaces_image_once_without_argv_or_carrier_leak(self):
        secret = "synthetic-override"
        guest, carriers = process.prepare_command(["/usr/bin/printenv"], environment={"TOKEN": secret})
        self.assertNotIn(secret, str(guest))
        result = subprocess.run(guest, env={"TOKEN": "image", **carriers}, capture_output=True, text=True, check=True)
        entries = result.stdout.splitlines()
        self.assertEqual([item for item in entries if item.startswith("TOKEN=")], [f"TOKEN={secret}"])
        for name in carriers:
            self.assertNotIn(name, result.stdout)
        self.assertEqual(result.stderr, "")

    def test_only_requested_keys_cross_literal_and_unexpanded(self):
        values = {"EMPTY": "", "key": "a=b=c", "value": "'\n$(printf injected) `id` $HOME *\n", "folder": "ü"}
        command = [sys.executable, "-I", "-c", "import os,json; print(json.dumps(dict(os.environ)))"]
        guest, carriers = process.prepare_command(command, environment=values)
        self.assertEqual(guest[:5], ["/bin/bash", "--noprofile", "--norc", "-p", "-c"])
        seen = json.loads(subprocess.check_output(guest, env={"EMPTY": "old", "PRESERVED": "image", **carriers}))
        self.assertEqual({key: seen[key] for key in values}, values)
        self.assertEqual(seen["PRESERVED"], "image")
        self.assertNotIn("HOST_ONLY", seen)
        self.assertFalse(carriers.keys() & seen.keys())

    def test_missing_carrier_does_not_start_target_with_partial_environment(self):
        guest, carriers = process.prepare_command(["/usr/bin/printenv"],
                                                  environment={"TOKEN": "synthetic", "EMPTY": ""})
        carriers.popitem()
        result = subprocess.run(guest, env=carriers, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertNotIn(b"synthetic", result.stderr)

    def test_process_environment_without_inheriting_the_host(self):
        command, carriers = process.prepare_command(["/usr/bin/printenv"], environment={"TOKEN": "guest-value"})
        self.assertNotIn("guest-value", str(command))
        self.assertNotIn("HOST_ONLY", carriers)
        output = subprocess.check_output(command, env={"TOKEN": "image", **carriers}, text=True)
        self.assertIn("TOKEN=guest-value", output.splitlines())
        self.assertNotIn("SBX_EXEC_", output)
        self.assertNotIn("HOST_ONLY", output)

    def test_invalid_grant_is_not_an_uncertain_process(self):
        with patch("subprocess.Popen") as launch, self.assertRaises(ValueError):
            process.prepare_command(["true"], environment={"HOME": "/other"})
        launch.assert_not_called()

    def test_persistent_overrides_reach_command_but_not_receipt(self):
        command = ["/bin/bash", "-ec", "/usr/bin/printenv nonce; exit 41"]
        with patch.dict(os.environ, clear=True):
            guest, carriers = process.prepare_command(command, environment={"nonce": "literal"})
            self.assertFalse(os.environ)
        self.assertNotIn("literal", str(guest))
        result = subprocess.run(guest, env=carriers, capture_output=True, text=True)
        self.assertEqual(result.returncode, 41)
        self.assertEqual(result.stdout, "literal\n")
        self.assertEqual(result.stderr, "")

    def test_guest_environment_cannot_set_host_loader_options_or_escape_its_call(self):
        original = {"DYLD_LIBRARY_PATH": "/host", "TOKEN": "host-token"}
        grants = {"DYLD_LIBRARY_PATH": "/guest", "PYTHONPATH": "guest-only", "TOKEN": "guest-token"}
        with patch.dict(os.environ, original, clear=True):
            guest, carriers = process.prepare_command(["/bin/bash"], environment=grants)
            self.assertEqual(dict(os.environ), original)
        self.assertTrue(carriers.keys().isdisjoint(grants))
        for value in grants.values():
            self.assertIn(value, carriers.values())
            self.assertNotIn(value, str(guest))
