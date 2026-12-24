from contextlib import redirect_stderr, redirect_stdout
import io
import ssl
import subprocess
import unittest
from unittest.mock import patch

from sbx.host_cas import capture_host_cas
from fixtures import CA, LEAF, OTHER_CA


class HostCATests(unittest.TestCase):
    def capture(self, output, status=0):
        def run(command, **options):
            self.assertEqual(list(map(str, command)), ["/fake/sbx-builder", "host-cas"])
            self.assertEqual(options.get("stdin"), subprocess.DEVNULL)
            self.assertNotIn("API_TOKEN", options["env"])
            return subprocess.CompletedProcess(command, status, output, b"private-marker")

        with (
            patch.dict("os.environ", API_TOKEN="private-marker"),
            patch("shutil.which", return_value="/fake/sbx-builder"), patch("subprocess.run", side_effect=run),
        ):
            return capture_host_cas()

    def test_empty_and_multiple_roots_bind_the_exact_snapshot_without_printing_it(self):
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.capture(b"").certificates, ())
            roots = self.capture(OTHER_CA + CA)
            self.assertEqual(roots.certificates, (OTHER_CA, CA))
            self.assertEqual(roots.fingerprint, self.capture(OTHER_CA + CA).fingerprint)
            self.assertNotEqual(roots.fingerprint, self.capture(CA).fingerprint)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("CERTIFICATE", repr(roots))

    def test_helper_failure_discards_even_valid_output_and_diagnostics(self):
        for status in (1, -9):
            with self.subTest(status=status):
                with self.assertRaises(ValueError) as error:
                    self.capture(CA, status)
                self.assertNotRegex(str(error.exception), "private-marker|CERTIFICATE")

    def test_every_pem_block_must_be_exactly_one_public_ca(self):
        key = b"-----BEGIN PRIVATE KEY-----\nprivate-marker\n-----END PRIVATE KEY-----\n"
        der = ssl.PEM_cert_to_DER_cert(CA.decode())
        for data in (
            key, key + CA, CA + key, CA + b"extra", CA + LEAF, CA[:-10],
            CA.replace(b"MIIB", b"M!IIB"), CA.replace(b"MIIB", b"M\x00IIB"),
            CA.replace(b"MIIB", b"\nMIIB"), CA.replace(b"44=", b"45="),
            *(ssl.DER_cert_to_PEM_cert(raw).encode() for raw in (der[:-1], der + b"junk", der + der)),
        ):
            with self.subTest(size=len(data)):
                with self.assertRaises(ValueError) as error:
                    self.capture(data)
                self.assertNotRegex(str(error.exception), "private-marker|CERTIFICATE")
