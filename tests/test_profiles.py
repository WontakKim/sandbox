from contextlib import contextmanager
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
            fields = list(info)
            fields[stat.ST_UID] = uid
            # The tuple alone omits nanosecond timestamps used to detect changes during capture.
            metadata = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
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

    def test_profiles_directory_can_still_be_selected_explicitly(self):
        (self.root / "profiles").mkdir()
        for arguments in (("./profiles",), ("--", "profiles")):
            with self.subTest(arguments=arguments):
                result = self.launch(*arguments)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("container", result.stderr)

    def test_profiles_does_not_forward_arguments(self):
        (self.root / "profiles").mkdir()
        for extra in (".", "--"):
            with self.subTest(extra=extra):
                result = self.launch("profiles", extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("usage: sbx", result.stderr)
                self.assertNotIn("container", result.stderr)
