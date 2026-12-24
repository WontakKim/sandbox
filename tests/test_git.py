from contextlib import chdir, redirect_stderr
import getopt
from io import StringIO
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sbx.runtime import git, process
from sbx.session import client


USER = {"name": "Synthetic Host", "email": "host@example.invalid"}


class GitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.home / ".gitconfig"
        self.repo = self.root / "workspace"
        self.repo.mkdir()
        self.enterContext(chdir(self.repo))
        self.enterContext(patch.dict(os.environ, clear=True, PATH=os.environ["PATH"], HOME=str(self.home),
                                     XDG_CONFIG_HOME=str(self.root / "xdg"), GIT_CONFIG_NOSYSTEM="1",
                                     GIT_ALLOW_PROTOCOL="", GIT_CEILING_DIRECTORIES=str(self.root)))
        subprocess.run(["git", "init", "--quiet", "--template="], check=True)
        system = self.root / "guest-system"
        system.write_text("[probe]\npreserved = original\n[user]\nname = System\n")
        self.enterContext(patch.object(git, "SYSTEM_CONFIG", str(system)))

    def test_capture_reads_only_global_name_and_email_without_includes(self):
        self.config.write_text('[user]\nname = Synthetic Host\nemail = host@example.invalid\n'
                               '[include]\npath = included\n[probe]\nexcluded = not-for-guest\n')
        (self.home / "included").write_text("[user]\nname = Included\n")
        local = self.repo / ".git/config"
        with local.open("a") as config:
            config.write("[user]\nemail = local@example.invalid\n")
        os.environ.update(GIT_CONFIG_GLOBAL=str(local), GIT_DIR=str(self.repo / ".git"),
                          GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="user.name", GIT_CONFIG_VALUE_0="Not Host")
        self.assertEqual(git.capture_git_user({}), USER)

    def test_no_config_and_explicit_user_do_not_query_git(self):
        with patch("subprocess.run", side_effect=AssertionError("unexpected host Git lookup")):
            with self.subTest("bypass"):
                self.assertEqual(git.capture_git_user({}, use_config=False), {})
            with self.subTest("configured"):
                self.assertEqual(git.capture_git_user({"user": USER}), USER)

    def test_explicit_user_requires_only_nonempty_text_name_and_email(self):
        for user in (None, False, "", [], {}, {"name": "name"}, {"email": "email"}, {**USER, "extra": 1},
                     *({**USER, key: value} for key in USER for value in
                       (True, 42, None, "", "  ", "private\0text", "private\udfff"))):
            with self.subTest(user=user):
                with self.assertRaisesRegex(ValueError, "git.user") as error:
                    git.validate_git_user(user)
                self.assertNotIn("private", str(error.exception))
                with self.assertRaises(ValueError):
                    git.capture_git_user({"user": user})

    def test_missing_and_partial_xdg_identity(self):
        user = git.capture_git_user({})
        self.assertEqual(user, {})
        args, host = process.prepare_guest_exec(Path("/container"), "sandbox", [], ["true"], git_user=user)
        self.assertEqual(args, [Path("/container"), "exec", "-it", "sandbox", "true"])
        self.assertIsNone(host)
        config = self.root / "xdg/git/config"
        config.parent.mkdir(parents=True)
        config.write_text('[user]\nname = "  Sýnthetic  "\n')
        self.assertEqual(git.capture_git_user({}), {"name": "  Sýnthetic  "})
        config.write_text('[user]\nname = ""\n')
        self.assertEqual(git.capture_git_user({}), {"name": ""})

    def test_unavailable_host_identity_does_not_stop_launch_or_expose_values(self):
        for contents in (b"[user]\nname = synthetic\xff\n", b"[broken synthetic\n"):
            with self.subTest(contents=contents), redirect_stderr(StringIO()) as stderr:
                self.config.write_bytes(contents)
                self.assertEqual(git.capture_git_user({}), {})
                self.assertIn("warning", stderr.getvalue())
                self.assertNotIn("synthetic", stderr.getvalue())
        with redirect_stderr(StringIO()):
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 5)):
                self.assertEqual(git.capture_git_user({}), {})
            os.environ["PATH"] = str(self.root / "no-git")
            self.assertEqual(git.capture_git_user({}), {})

    def guest(self, command, *, user=USER, environment=None):
        args, host = process.prepare_guest_exec(Path("/container"), "sandbox", [], command,
                                                 git_user=user, environment=environment)
        return self.forwarded(args, host, user)

    def forwarded(self, args, host, user):
        for value in user.values():
            self.assertNotIn(value, str(args))
        # Simulate Apple exec's bare-name environment forwarding only.
        flags, (_, *shell) = getopt.getopt(args[3:], "", ["env="])
        image = os.environ.copy()
        del image["GIT_CONFIG_NOSYSTEM"]
        return shell, image | {name: host[name] for _, name in flags}

    def test_guest_global_local_and_environment_precedence_without_file_edits(self):
        self.config.write_text("[user]\nname = Guest\n")
        local = self.repo / ".git/config"
        before = {self.config: self.config.read_bytes(), local: local.read_bytes()}
        command = ["git", "var", "GIT_AUTHOR_IDENT"]
        shell, env = self.guest(command)
        self.assertTrue(subprocess.check_output(shell, env=env).startswith(b"Guest <host@example.invalid> "))
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        with local.open("a") as config:
            config.write("[user]\nname = Local\nemail = local@example.invalid\n")
        self.assertTrue(subprocess.check_output(shell, env=env).startswith(b"Local <local@example.invalid> "))
        shell, env = self.guest(command, environment={"GIT_AUTHOR_NAME": "Explicit"})
        self.assertTrue(subprocess.check_output(shell, env=env).startswith(b"Explicit <local@example.invalid> "))
        shell, env = self.guest(["git", "config", "--global", "probe.write", "true"])
        subprocess.run(shell, env=env, check=True)
        self.assertIn("write = true", self.config.read_text())

    def test_explicit_system_path_is_not_replaced(self):
        path = self.root / "custom"
        path.write_text("[user]\nname = Custom\n")
        command = ["git", "config", "--get", "user.name"]
        override = {"GIT_CONFIG_SYSTEM": str(path)}
        with self.subTest("grant"):
            shell, env = self.guest(command, environment=override)
            self.assertFalse(any(USER["email"] in value for value in env.values()))
            self.assertEqual(subprocess.check_output(shell, env=env), b"Custom\n")
        with self.subTest("image"):
            shell, env = self.guest(command)
            self.assertEqual(subprocess.check_output(shell, env=env | override), b"Custom\n")

    def test_persistent_identity_reaches_git_but_not_receipt_or_instance(self):
        directory = Path(self.enterContext(TemporaryDirectory(prefix="result-", dir="/tmp")))
        nonce = directory.name.removeprefix("result-")
        command = ["/bin/bash", "-ec", 'git config --get user.email; exit 42']
        instance = {"id": "sandbox", "generation": {"identity": {"command": command}}}
        with (patch("subprocess.Popen") as launch, patch.object(client, "observe") as receipt,
              patch.object(client, "restore_terminal", return_value=True) as restore):
            launch.return_value.__enter__.return_value.wait.return_value = 0
            receipt.return_value = f"{nonce} 42\n".encode()
            status = client.run_guest(Path("/container"), instance, nonce, (None, True), [], git_user=USER)
        self.assertEqual(status, 42)
        restore.assert_called_once_with(None, True)
        for value in USER.values():
            self.assertNotIn(value, str((instance, receipt.call_args)))
        shell, env = self.forwarded(*launch.call_args.args, launch.call_args.kwargs["env"], USER)
        # Skip Linux setpriv and inspect helper environments instead of running Linux-only mv -T.
        observer = shell[shell.index("/bin/bash"):]
        script = observer.index("-c") + 1
        original = observer[script]
        observer[script] = '''function /bin/mkdir { /usr/bin/printenv >&2; }
function /bin/mv { /usr/bin/printenv >&2; }
source /dev/stdin'''
        result = subprocess.run(observer, input=original, env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "host@example.invalid\n")
        self.assertNotIn(USER["email"], result.stderr)
        self.assertEqual((directory / "staging").read_text(), f"{nonce} 42\n")

    def test_terminated_child_preserves_status_and_removes_config(self):
        shell, env = self.guest(["/bin/bash", "-c", 'printf %s "$GIT_CONFIG_SYSTEM"; kill -TERM "$$"'])
        result = subprocess.run(shell, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 143)
        self.assertTrue(result.stdout)
        self.assertFalse(Path(result.stdout).exists())
        self.assertNotIn(USER["email"], result.stderr)

    def test_missing_carrier_does_not_start_child(self):
        shell, _ = self.guest(["/usr/bin/printenv"])
        result = subprocess.run(shell, env=os.environ, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_git_values_are_literal_and_cannot_add_config_entries(self):
        user = {"name": '  Sýnthetic "quote" #; = \\ $(false) `false` \t\b\r\n[probe]\ninjected = yes  ',
                "email": '"escaped"@example.invalid'}
        shell, env = self.guest(["git", "config", "--null", "--get-regexp", "^(user|probe)\\."], user=user)
        result = subprocess.run(shell, env=env, capture_output=True, check=True)
        self.assertCountEqual(result.stdout.decode().split("\0"), ["probe.preserved\noriginal", "user.name\nSystem",
                                                                  "user.name\n" + user["name"],
                                                                  "user.email\n" + user["email"], ""])
        self.assertEqual(result.stderr, b"")

    def test_invalid_captured_fields_fail_before_launch(self):
        for user in ({"name": 42}, {"email": "private\x00"}, {"name": "private\ud800"}, {"extra": "private"}):
            with self.subTest(user=user):
                with self.assertRaises(ValueError) as error:
                    process.prepare_guest_exec(Path("/container"), "sandbox", [], ["true"], git_user=user)
                self.assertNotIn("private", str(error.exception))
        instance = {"id": "sandbox", "generation": {"identity": {"command": ["true"]}}}
        with patch("subprocess.Popen") as launch, self.assertRaises(client.ClientNotStarted):
            client.run_guest(Path("/container"), instance, "a" * 32, (None, True), [], git_user={"name": 42})
        launch.assert_not_called()

    def test_session_defaults_are_private_and_removed_after_child_exit(self):
        command = [sys.executable, "-I", "-c", '''
import os, stat, subprocess
path = os.environ["GIT_CONFIG_SYSTEM"]
assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
assert not any(k.startswith("SBX_EXEC_") for k in os.environ)
print(path, flush=True)
subprocess.run(["git", "config", "--get", "probe.preserved"], check=True)
for role in ("AUTHOR", "COMMITTER"):
    subprocess.run(["git", "var", f"GIT_{role}_IDENT"], check=True)
raise SystemExit(37)
''']
        paths = []
        for _ in range(2):
            shell, env = self.guest(command)
            result = subprocess.run(shell, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 37, result.stderr)
            self.assertEqual(result.stderr, "")
            path, preserved, author, committer = result.stdout.splitlines()
            self.assertEqual(preserved, "original")
            for identity in (author, committer):
                self.assertTrue(identity.startswith("Synthetic Host <host@example.invalid> "), identity)
            self.assertFalse(Path(path).is_relative_to(self.root))
            self.assertFalse(Path(path).exists())
            paths.append(path)
        self.assertNotEqual(*paths)
        self.assertFalse(self.config.exists())
