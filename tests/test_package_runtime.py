import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import package_runtime


class RuntimePackagingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name).resolve() / "stage"
        self.source.mkdir()
        for name in package_runtime.RUNTIME_FILES:
            (self.source / name).touch()
        for name in (".git", "artifacts", "docs", "tests", "node_modules"):
            (self.source / name).mkdir()
            (self.source / name / "example").touch()
        for name in (".env", "ple-run", "ple_checkpoint.py", "package_runtime.py"):
            (self.source / name).touch()

    def test_cleanup_preserves_both_solver_toolchains(self):
        with patch.object(package_runtime, "BUILD_SOURCE", self.source):
            package_runtime.stage(self.source)
        self.assertEqual({p.name for p in self.source.iterdir()}, package_runtime.RUNTIME_FILES)
        for name in ("ifc-route-tools.ts", "generate_from_scenes.py", "study-tools.ts", "nominal_crossings.py"):
            self.assertTrue((self.source / name).is_file(), name)

    def test_missing_either_toolchain_aborts_before_cleanup(self):
        for name in ("generate_from_scenes.py", "study-tools.ts"):
            with self.subTest(name=name), patch.object(package_runtime, "BUILD_SOURCE", self.source):
                (self.source / name).unlink()
                with self.assertRaisesRegex(ValueError, "Missing regular runtime source"):
                    package_runtime.stage(self.source)
                self.assertTrue((self.source / "docs" / "example").is_file())
                (self.source / name).touch()

    def test_refuses_to_prune_a_checkout(self):
        with self.assertRaisesRegex(ValueError, "isolated"):
            package_runtime.stage(self.source)
        self.assertTrue((self.source / ".env").is_file())

    def test_every_required_source_exists_in_checkout(self):
        repo = Path(__file__).resolve().parents[1]
        for name in package_runtime.RUNTIME_FILES:
            self.assertTrue((repo / name).is_file(), name)
            self.assertFalse((repo / name).is_symlink(), name)


if __name__ == "__main__":
    unittest.main()
