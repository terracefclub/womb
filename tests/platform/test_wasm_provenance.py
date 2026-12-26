import base64
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


spec = importlib.util.spec_from_file_location("wasm_provenance", Path(__file__).resolve().parents[2] / "platform/windmill/source/wasm-provenance.py")
wasm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wasm)
MODULE = b"\0asm\x01\0\0\0"
OTHER = MODULE + b"\0\x02\x01x"
INTEGRITY = "sha512-" + base64.b64encode(bytes(64)).decode()


class ProvenanceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.modules = self.root / "node_modules"
        self.output = self.root / "build"
        self.output.mkdir()
        self.lock_path = self.root / "package-lock.json"
        self.lock = {"lockfileVersion": 3, "packages": {"": {}}}

    def install(self, path, name, version="1.0.0", contents=MODULE, locked=True):
        pkg = self.root / path
        pkg.mkdir(parents=True)
        (pkg / "engine.wasm").write_bytes(contents)
        (pkg / "package.json").write_text(json.dumps({"name": name, "version": version}))
        if locked:
            self.lock["packages"][path] = {
                "version": version, "resolved": f"https://registry.npmjs.org/{name}/-/test.tgz",
                "integrity": INTEGRITY,
            }
        self.lock_path.write_text(json.dumps(self.lock))
        return pkg

    def test_matching_scoped_and_nested_dependencies_is_deterministic(self):
        owner = "node_modules/outer/node_modules/@scope/parser"
        self.install(owner, "@scope/parser")
        self.install("node_modules/other", "other", contents=OTHER)
        (self.output / "b.abc.wasm").write_bytes(OTHER)
        (self.output / "a.def.wasm").write_bytes(MODULE)
        receipt = wasm.capture(self.lock_path, self.modules)
        report = wasm.match(self.lock_path, receipt, self.output, expect_count=2)
        self.assertEqual(report["emittedFiles"], 2)
        self.assertEqual([item["path"] for item in report["files"]], ["a.def.wasm", "b.abc.wasm"])
        self.assertEqual(report["files"][0]["package"]["name"], "@scope/parser")
        self.assertEqual(report["files"][0]["npmPaths"], [owner + "/engine.wasm"])
        self.assertEqual(report, wasm.match(self.lock_path, receipt, self.output, expect_count=2))

    def test_expected_count_and_unknown_output_fail(self):
        self.install("node_modules/parser", "parser")
        output = self.output / "asset.wasm"
        output.write_bytes(MODULE)
        receipt = wasm.capture(self.lock_path, self.modules)
        with self.assertRaisesRegex(ValueError, "count differs"):
            wasm.match(self.lock_path, receipt, self.output, expect_count=2)
        output.write_bytes(OTHER)
        with self.assertRaisesRegex(ValueError, "no npm match"):
            wasm.match(self.lock_path, receipt, self.output)

    def test_same_bytes_under_different_identities_are_ambiguous(self):
        self.install("node_modules/first", "first")
        self.install("node_modules/second", "second")
        (self.output / "asset.wasm").write_bytes(MODULE)
        with self.assertRaisesRegex(ValueError, "multiple npm identities"):
            wasm.match(self.lock_path, wasm.capture(self.lock_path, self.modules), self.output)

    def test_two_copies_of_same_identity_record_both_sources(self):
        self.install("node_modules/first", "first")
        self.install("node_modules/outer/node_modules/first", "first")
        (self.output / "asset.wasm").write_bytes(MODULE)
        result = wasm.match(self.lock_path, wasm.capture(self.lock_path, self.modules), self.output)
        self.assertEqual(len(result["files"][0]["npmPaths"]), 2)

    def test_unlocked_nested_package_does_not_inherit_outer_identity(self):
        self.install("node_modules/outer", "outer")
        self.install("node_modules/outer/node_modules/nested", "nested", locked=False)
        with self.assertRaisesRegex(ValueError, "no owning npm lock package"):
            wasm.capture(self.lock_path, self.modules)

    def test_installed_version_and_lock_digest_are_independently_checked(self):
        package = self.install("node_modules/parser", "parser")
        receipt = wasm.capture(self.lock_path, self.modules)
        (package / "package.json").write_text(json.dumps({"name": "parser", "version": "9.9.9"}))
        with self.assertRaisesRegex(ValueError, "differs from npm lock"):
            wasm.capture(self.lock_path, self.modules)
        self.lock_path.write_text(json.dumps(self.lock, indent=2))
        with self.assertRaisesRegex(ValueError, "another npm lock"):
            wasm.match(self.lock_path, receipt, self.output)

    def test_symlink_and_invalid_wasm_fail(self):
        pkg = self.install("node_modules/parser", "parser")
        receipt = wasm.capture(self.lock_path, self.modules)
        emitted = self.output / "asset.wasm"
        emitted.symlink_to(pkg / "engine.wasm")
        with self.assertRaisesRegex(ValueError, "nonregular WASM"):
            wasm.match(self.lock_path, receipt, self.output)
        emitted.unlink()
        emitted.write_bytes(b"wrong format")
        with self.assertRaisesRegex(ValueError, "magic mismatch"):
            wasm.match(self.lock_path, receipt, self.output)

    def test_rejects_unpinned_registry_archive(self):
        path = "node_modules/parser"
        self.install(path, "parser")
        self.lock["packages"][path]["integrity"] = "sha512-no"
        self.lock_path.write_text(json.dumps(self.lock))
        with self.assertRaisesRegex(ValueError, "integrity"):
            wasm.capture(self.lock_path, self.modules)


if __name__ == "__main__":
    unittest.main()
