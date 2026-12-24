from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rich.color import Color
from rich.console import Console
from rich.text import Text

import sbx
from sbx.profiles import capture_profile, validate_certificate_names


# Synthetic public test certificates; the signing keys were discarded at generation.
CA = b"""-----BEGIN CERTIFICATE-----
MIIBPzCB5qADAgECAgkArgUxcDOuwLEwCgYIKoZIzj0EAwIwGzEZMBcGA1UEAwwQ
c2J4LVRSVUUuaW52YWxpZDAeFw0yNjEyMjIwNzQ3MTZaFw0zNjEyMTkwNzQ3MTZa
MBsxGTAXBgNVBAMMEHNieC1UUlVFLmludmFsaWQwWTATBgcqhkjOPQIBBggqhkjO
PQMBBwNCAARa1p1BVmmKifqeihHddBCkmYiL2TeAuTGazffK+a7eFi/4/SGLPVDt
YGrInNN1E1B1+vRxEqNFx0KKD1v3MSopoxMwETAPBgNVHRMBAf8EBTADAQH/MAoG
CCqGSM49BAMCA0gAMEUCIEc5pV3r7CenU/DBk7uG+QqMyfXCm9RcBircraccwtq8
AiEA6g7CIePK16GHrb9d5659cZK5wz7Gh4QjZ/LEhmqdk44=
-----END CERTIFICATE-----
"""

LEAF = b"""-----BEGIN CERTIFICATE-----
MIIBPjCB5aADAgECAgkAmZqs43dGI4YwCgYIKoZIzj0EAwIwHDEaMBgGA1UEAwwR
c2J4LUZBTFNFLmludmFsaWQwHhcNMjYxMjIyMDc0NzE2WhcNMzYxMjE5MDc0NzE2
WjAcMRowGAYDVQQDDBFzYngtRkFMU0UuaW52YWxpZDBZMBMGByqGSM49AgEGCCqG
SM49AwEHA0IABH68GWKcmvForDoi0zrjNKuoDVPKmE5yXWvFKNuWVJ4oL+fkSUdS
huFHjwhLiGhzvBgpox6dV0uQv8p6+EUzOROjEDAOMAwGA1UdEwEB/wQCMAAwCgYI
KoZIzj0EAwIDSAAwRQIhALcEI47LQPF3WJAwDkhrUoCxUNi0bjVsZwMvYxaH9vyh
AiAmWf77NLmxreSppH7MESZQOQ6zjPTQrJFtkhzCfPnpXQ==
-----END CERTIFICATE-----
"""


@contextmanager
def simulate_owner(path, uid):
    target = path.stat()

    def with_owner(read_stat):
        def get_status(*args, **kwargs):
            info = read_stat(*args, **kwargs)
            if not os.path.samestat(info, target):
                return info
            # The pickle arguments preserve nanosecond timestamps without duplicating tuple fields.
            values, metadata = info.__reduce__()[1]
            fields = list(values)
            fields[stat.ST_UID] = uid
            return os.stat_result(fields, metadata)

        return get_status

    with patch("os.stat", with_owner(os.stat)), patch("os.fstat", with_owner(os.fstat)):
        yield


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.profiles = self.home / ".sandbox/profiles"
        self.enterContext(patch.dict("os.environ", HOME=str(self.home)))
        self.addCleanup(os.umask, os.umask(0o022))

    def launch(self, *arguments, home=None):
        return subprocess.run(
            [shutil.which("sbx"), *arguments], cwd=self.root,
            env={"HOME": home if home is not None else str(self.home), "PATH": str(self.root)},
            capture_output=True, text=True, timeout=5,
        )

    def create_profile(self, name="company"):
        certs = self.profiles / name / "certs"
        certs.mkdir(parents=True)
        (certs / "root.crt").write_bytes(CA)
        return certs

    def assert_inventory_rejected(self):
        result = self.launch("profiles")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("profile", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("CERTIFICATE", result.stderr)
        self.assertNotIn("MIIBP", result.stderr)
        self.assertNotIn("PRIVATE KEY", result.stderr)
        return result.stderr

    def test_invalid_names_and_reserved_names_cannot_select_real_certificates(self):
        for name in ("A", "bad_name", "-name", "name-", "naïve", "a" * 64, "sbx-foo",
                     "images", "profiles", "build", "ls", "shell", "stop", "rm",
                     "ubuntu", "claude", "codex"):
            with self.subTest(name=name):
                self.create_profile(name)
                with self.assertRaises(ValueError):
                    capture_profile(name)
                shutil.rmtree(self.profiles / name)
        self.create_profile("Bad")
        self.assert_inventory_rejected()

    def assert_churn_rejected(self, change, during=1):
        load = ssl.SSLContext.load_verify_locations
        count = 0
        has_changed = False

        def change_during_validation(context, *args, **kwargs):
            nonlocal count, has_changed
            load(context, *args, **kwargs)
            count += 1
            if count == during:
                change()
                has_changed = True

        with patch.object(ssl.SSLContext, "load_verify_locations", change_during_validation):
            with self.assertRaises((ValueError, OSError)):
                capture_profile("company")
        self.assertTrue(has_changed)

    def test_another_launcher_can_create_state_during_profile_capture(self):
        self.create_profile()
        load = ssl.SSLContext.load_verify_locations
        state = self.profiles.parent / "state"

        def first_startup(context, *args, **kwargs):
            load(context, *args, **kwargs)
            state.mkdir(mode=0o700, exist_ok=True)

        with patch.object(ssl.SSLContext, "load_verify_locations", first_startup):
            self.assertEqual(capture_profile("company").certificates, (("root.crt", CA),))
        self.assertTrue(state.is_dir())

    def test_rejects_new_certificate_during_capture(self):
        certs = self.create_profile()
        self.assert_churn_rejected(lambda: (certs / "added.crt").write_bytes(CA))

    def test_rejects_replaced_private_tree_during_capture(self):
        self.create_profile()

        def replace_tree():
            self.profiles.parent.rename(self.root / "original")
            self.create_profile()

        self.assert_churn_rejected(replace_tree)

    def test_rechecks_earlier_files_after_reading_the_rest(self):
        certs = self.create_profile()
        first = certs / "first.crt"
        first.write_bytes(CA)
        self.assert_churn_rejected(lambda: first.write_bytes(LEAF), during=2)
        self.assertEqual(first.read_bytes(), LEAF)

    def test_rejects_trust_material_controlled_by_other_users(self):
        certs = self.create_profile()
        root = certs / "root.crt"
        with simulate_owner(root, os.getuid()):
            self.assertEqual(capture_profile("company").certificates, (("root.crt", CA),))
        for path in (self.profiles.parent, self.profiles, certs.parent, certs, root):
            mode = path.stat().st_mode
            for permission in (0o020, 0o002):
                with self.subTest(path=path, permission=permission):
                    path.chmod(mode | permission)
                    try:
                        with self.assertRaises(ValueError):
                            capture_profile("company")
                    finally:
                        path.chmod(mode)
            with self.subTest("foreign owner", path=path), simulate_owner(path, os.getuid() + 1):
                with self.assertRaises(ValueError):
                    capture_profile("company")

    def test_certificates_must_be_regular_files_without_external_aliases(self):
        certs = self.create_profile()
        root = certs / "root.crt"
        alias = self.root / "alias"
        alias.hardlink_to(root)
        with self.subTest("hard link"):
            self.assert_inventory_rejected()
        alias.unlink()
        extra = certs / "extra.crt"
        extra.mkdir()
        with self.subTest("directory"):
            self.assert_inventory_rejected()
            before = len(os.listdir("/dev/fd"))
            with self.assertRaises((OSError, ValueError)):
                capture_profile("company")
            self.assertEqual(len(os.listdir("/dev/fd")), before)
        extra.rmdir()
        os.mkfifo(extra)
        with self.subTest("fifo with no writer"):
            self.assert_inventory_rejected()

    def test_rejects_links_at_every_level_including_missing_targets(self):
        certs = self.create_profile()
        other = self.root / "other"
        for path in (self.profiles.parent, self.profiles, certs.parent, certs, certs / "root.crt"):
            with self.subTest(path=path):
                path.rename(other)
                path.symlink_to(other)
                try:
                    self.assert_inventory_rejected()
                    with self.assertRaises((OSError, ValueError)):
                        capture_profile("company")
                finally:
                    path.unlink()
                    other.rename(path)
        shutil.rmtree(self.profiles)
        self.profiles.symlink_to(other)
        self.assert_inventory_rejected()

    def test_profile_does_not_allow_non_certificate_material(self):
        certs = self.create_profile()
        (certs.parent / "login.key").write_text("not a certificate")
        self.assert_inventory_rejected()

    def test_case_aliases_are_ambiguous_even_on_a_case_sensitive_volume(self):
        with self.assertRaises(ValueError):
            validate_certificate_names(["Company.crt", "company.crt"])

    def test_only_unambiguous_crt_files_are_accepted(self):
        certs = self.create_profile()
        (certs / "Root_CA-1.crt").write_bytes(CA)
        for filename in ("Root CA-1.crt", "root.pem", ".hidden.crt", "-flag.crt", "new\nline.crt"):
            with self.subTest(filename=filename):
                extra = certs / filename
                extra.write_bytes(CA)
                with self.assertRaises(ValueError):
                    capture_profile("company")
                extra.unlink()
        self.assertEqual(len(capture_profile("company").certificates), 2)

    def test_profile_selection_requires_the_exact_on_disk_name(self):
        self.create_profile("Company")
        with self.assertRaises((ValueError, FileNotFoundError)):
            capture_profile("company")

    def test_profile_selection_cannot_traverse_outside_the_inventory(self):
        self.create_profile("../outside")
        for name in ("../outside", str(self.profiles.parent / "outside"), "", ".", ".."):
            with self.subTest(name=name), self.assertRaises(ValueError):
                capture_profile(name)

    def test_requires_one_public_pem_object_only(self):
        root = self.create_profile() / "root.crt"
        key_marker = b"-----BEGIN PRIVATE KEY-----\nnot-a-key\n-----END PRIVATE KEY-----\n"
        for data in (b"", key_marker, key_marker + CA, CA + key_marker, CA + CA, CA + b"extra",
                     CA.replace(b"MIIB", b"M!IIB"), CA.replace(b"MIIB", b"M\x00IIB"),
                     CA.replace(b"MIIB", b"\nMIIB"), CA.replace(b"44=", b"45=")):
            with self.subTest(size=len(data)):
                root.write_bytes(data)
                with self.assertRaises(ValueError):
                    capture_profile("company")
        root.write_bytes(CA + key_marker)
        self.assert_inventory_rejected()

    def test_each_decoded_object_must_be_exactly_one_ca(self):
        extra = self.create_profile() / "second.crt"
        der = ssl.PEM_cert_to_DER_cert(CA.decode())
        for data in (der[:-1], der + b"junk", der + der):
            with self.subTest(size=len(data)):
                extra.write_text(ssl.DER_cert_to_PEM_cert(data))
                with self.assertRaises(ValueError):
                    capture_profile("company")
        extra.write_bytes(LEAF)
        error = self.assert_inventory_rejected()
        self.assertIn("company", error)
        self.assertIn("second.crt", error)

    def test_missing_certs_or_removed_profile_is_not_optional_when_selected(self):
        certs = self.create_profile()
        shutil.rmtree(certs)
        self.assert_inventory_rejected()
        with self.assertRaises((ValueError, OSError)):
            capture_profile("company")
        shutil.rmtree(self.profiles)
        with self.assertRaises((ValueError, OSError)):
            capture_profile("company")

    def test_no_partial_inventory_or_fallback_for_an_empty_profile(self):
        self.create_profile("another")
        certs = self.create_profile()
        (certs / "root.crt").unlink()
        self.assert_inventory_rejected()
        with self.assertRaises(ValueError):
            capture_profile("company")

    def test_capture_binds_exact_bytes_ordered_names_and_profile_identity(self):
        certs = self.create_profile()
        original = capture_profile("company")
        self.assertEqual(original.name, "company")
        self.assertEqual(original.fingerprint, capture_profile("company").fingerprint)
        self.create_profile("other")
        self.assertNotEqual(original.fingerprint, capture_profile("other").fingerprint)

        root = certs / "root.crt"
        windows = CA.replace(b"\n", b"\r\n")
        root.write_bytes(windows)
        edited = capture_profile("company")
        self.assertNotEqual(original.fingerprint, edited.fingerprint)
        root.rename(certs / "another.crt")
        renamed = capture_profile("company")
        self.assertNotEqual(edited.fingerprint, renamed.fingerprint)
        root.write_bytes(CA)
        combined = capture_profile("company")
        self.assertNotEqual(original.fingerprint, combined.fingerprint)
        self.assertNotEqual(renamed.fingerprint, combined.fingerprint)
        shutil.rmtree(self.profiles)
        self.assertEqual(original.certificates, (("root.crt", CA),))
        self.assertEqual(combined.certificates, (("another.crt", windows), ("root.crt", CA)))

    def terminal_profiles(self, *, is_stderr_tty=False, **environment):
        with (
            patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.root),
                                    "TERM": "xterm", "COLUMNS": "80", **environment}, clear=True),
            patch("sys.argv", ["sbx", "profiles"]),
            redirect_stdout(io.StringIO()) as output, patch.object(output, "isatty", return_value=True),
            redirect_stderr(io.StringIO()) as errors, patch.object(errors, "isatty", return_value=is_stderr_tty),
        ):
            try:
                code = sbx.main()
            except SystemExit as error:
                code = error.code
        return code, output.getvalue(), errors.getvalue()

    def test_terminal_empty_inventory_shows_only_bold_headers(self):
        code, output, errors = self.terminal_profiles()
        self.assertEqual((code, errors), (0, ""))
        self.assertFalse(self.profiles.parent.exists())
        table = Text.from_ansi(output)
        self.assertEqual(table.plain.split(), ["NAME", "CERTS", "STATUS"])
        for label in table.plain.split():
            self.assertTrue(table.get_style_at_offset(Console(), table.plain.index(label)).bold, label)

    def test_terminal_counts_valid_certificates_and_right_aligns_the_totals(self):
        certs = self.create_profile("company")
        for number in range(9):
            (certs / f"extra-{number}.crt").write_bytes(CA)
        self.create_profile("branch")
        (self.profiles.parent / "config.toml").write_text("broken = [")
        code, output, errors = self.terminal_profiles()
        self.assertEqual((code, errors), (0, ""))
        table = Text.from_ansi(output)
        header, *rows = table.plain.splitlines()
        for row, name, count in zip(rows, ("branch", "company"), ("1", "10"), strict=True):
            self.assertEqual(row.split(), [name, count, "valid"])
            self.assertEqual(row.index(count) + len(count), header.index("CERTS") + len("CERTS"))
            self.assertEqual(row.index("valid"), header.index("STATUS"))
        style = table.get_style_at_offset(Console(), table.plain.index("valid"))
        self.assertEqual(style.color.number, Color.parse("green").number)
        code, plain, errors = self.terminal_profiles(NO_COLOR="1")
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(plain.splitlines(), table.plain.splitlines())

    def test_terminal_mixed_inventory_reports_each_failure_without_hiding_valid_profiles(self):
        (self.create_profile("empty") / "root.crt").unlink()
        (self.create_profile("leaf") / "second.crt").write_bytes(LEAF)
        self.create_profile("office")
        (self.profiles / "alias").symlink_to("office")
        code, output, errors = self.terminal_profiles()
        self.assertEqual(code, 2)
        table = Text.from_ansi(output)
        self.assertEqual([line.split() for line in table.plain.splitlines()], [
            ["NAME", "CERTS", "STATUS"],
            ["alias", "?", "invalid"],
            ["empty", "?", "invalid"],
            ["leaf", "?", "invalid"],
            ["office", "1", "valid"],
        ])
        style = table.get_style_at_offset(Console(), table.plain.index("invalid"))
        self.assertEqual(style.color.number, Color.parse("red").number)
        self.assertEqual(errors.count("WARNING"), 3)
        self.assertEqual(errors.count("sbx: WARNING: "), 3)
        code, table_output, warnings = self.terminal_profiles(is_stderr_tty=True)
        self.assertEqual((code, table_output), (2, output))
        diagnostics = Text.from_ansi(warnings)
        self.assertEqual(diagnostics.plain.splitlines(), [line.removeprefix("sbx: ") for line in errors.splitlines()])
        label = diagnostics.get_style_at_offset(Console(), 0)
        self.assertTrue(label.bold)
        self.assertEqual(label.color.number, Color.parse("yellow").number)
        self.assertIn("alias", errors)
        self.assertRegex(errors, r"empty.*certs/")
        self.assertRegex(errors, r"leaf.*second\.crt.*public PEM CA certificate")
        self.assertNotIn("MIIBP", output + errors)
        self.assertNotIn("CERTIFICATE", output + errors)
        result = self.launch("profiles")
        self.assertEqual((result.returncode, result.stdout), (2, ""))

    def test_terminal_ambiguous_profile_is_not_advertised_as_valid(self):
        self.create_profile()
        self.create_profile("office")
        listdir = os.listdir

        # A case-sensitive volume can list both spellings.
        def with_alias(directory):
            entries = listdir(directory)
            return [*entries, "Company"] if "company" in entries else entries

        with patch("os.listdir", with_alias):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                capture_profile("company")
            code, output, errors = self.terminal_profiles(NO_COLOR="1")
        self.assertEqual(code, 2)
        self.assertEqual([line.split() for line in output.splitlines()[1:]], [
            ["Company", "?", "invalid"], ["company", "?", "invalid"], ["office", "1", "valid"],
        ])
        self.assertIn("ambiguous", errors)

    def test_terminal_unsafe_names_are_literal_and_certificate_data_stays_private(self):
        self.create_profile("   ")
        self.create_profile("[red]bad\x1b[2J\n\u202e")
        (self.create_profile("files") / "[blue]\r'files'.pem").write_bytes(CA)
        (self.create_profile("key") / "extra.crt").write_bytes(b"-----BEGIN PRIVATE KEY-----\nsecret-data")
        code, output, errors = self.terminal_profiles(NO_COLOR="1")
        self.assertEqual(code, 2)
        self.assertEqual(output.count("\n"), 5)
        self.assertEqual(errors.count("WARNING"), 4)
        self.assertIn("[red]bad", output)
        self.assertEqual(errors.count("[red]bad"), 1)
        self.assertTrue(output.splitlines()[1].split("?")[0].strip(), "invisible profile name")
        self.assertIn("[blue]", errors)
        self.assertRegex(errors, "files.*unsafe certificate filename")
        self.assertIn("extra.crt", errors)
        for text in (output, errors):
            self.assertTrue(text.replace("\n", "").isprintable())
            self.assertNotIn("PRIVATE KEY", text)
            self.assertNotIn("secret-data", text)

    def test_terminal_unsafe_root_fails_without_rows_or_raw_controls(self):
        self.create_profile()
        self.profiles.parent.chmod(0o777)
        home = self.home.rename(self.root / "unsafe\x1b[2J\npath")
        code, output, errors = self.terminal_profiles(HOME=str(home), NO_COLOR="1")
        self.assertEqual((code, output), (2, ""))
        self.assertIn("not writable", errors)
        self.assertNotIn("\x1b", errors)
        self.assertNotIn("\npath", errors)

    def test_lists_only_names_without_launch_defaults_or_runtime(self):
        names = ["z-9", "a" * 63, "1"]
        for name in names:
            self.create_profile(name)
        (self.profiles.parent / "config.toml").write_text("broken = [")
        result = self.launch("profiles")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), sorted(names))
        self.assertEqual(result.stderr, "")

    def test_relative_home_does_not_import_trust_from_the_working_directory(self):
        self.create_profile("from-project")
        result = self.launch("profiles", home="home")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)

    def test_missing_inventory_is_empty_even_in_a_project_with_profiles(self):
        (self.root / "profiles").mkdir()
        (self.root / ".sandbox/profiles/local").mkdir(parents=True)
        result = self.launch("profiles")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.profiles.parent.exists())

    def test_help_lists_the_profiles_command(self):
        result = self.launch("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("profiles", result.stdout)

    def test_profiles_help_explains_the_local_check_and_redirected_output(self):
        result = self.launch("profiles", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        help_text = " ".join(result.stdout.lower().split())
        self.assertIn("local ca profiles", help_text)
        self.assertIn("one name per line", help_text)

    def test_profiles_does_not_forward_arguments(self):
        (self.root / "profiles").mkdir()
        for extra in (".", "--"):
            with self.subTest(extra=extra):
                result = self.launch("profiles", extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("usage: sbx", result.stderr)
                self.assertNotIn("container", result.stderr)
