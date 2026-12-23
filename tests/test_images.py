from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
import zipfile


class ImagePackagingTests(unittest.TestCase):
    def test_distributions_include_builtin_definitions(self):
        project = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            subprocess.run(
                ["uv", "build", "--offline", "--out-dir", output], cwd=project, check=True,
            )
            source, = output.glob("*.tar.gz")
            wheel, = output.glob("*.whl")
            prefix = source.name.removesuffix(".tar.gz")
            with tarfile.open(source) as archive, zipfile.ZipFile(wheel) as package:
                for name in ["ubuntu", "claude", "codex"]:
                    with self.subTest(name=name):
                        path = f"sbx/image/builtin/{name}/Containerfile"
                        definition = package.read(path)
                        self.assertTrue(definition.strip())
                        self.assertEqual(definition, (project / "src" / path).read_bytes())
                        with archive.extractfile(f"{prefix}/src/{path}") as member:
                            self.assertEqual(member.read(), definition)
