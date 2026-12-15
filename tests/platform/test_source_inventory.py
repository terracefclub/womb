"""Offline checks for runtime provenance inventory. Run with python3 -B tests/platform/test_source_inventory.py -v."""

import copy
import datetime
import importlib.util
from pathlib import Path
import unittest
import tempfile

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("source_inventory", ROOT / "tools/source_inventory.py")
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)
TODAY = datetime.date(2026, 12, 15)


class SourceInventory(unittest.TestCase):
    def setUp(self):
        self.rows = inventory.read_json(ROOT / inventory.INVENTORY)["components"]

    def test_repository_inventory(self):
        self.assertEqual(inventory.validate_coverage(ROOT, self.rows), [])
        for row in self.rows:
            with self.subTest(component=row["id"]):
                self.assertEqual(inventory.validate_component(ROOT, row, datetime.datetime.now(datetime.timezone.utc).date()), [])

    def test_missing_component_and_duplicate_fail(self):
        self.assertTrue(inventory.validate_coverage(ROOT, self.rows[1:]))
        self.assertTrue(inventory.validate_coverage(ROOT, self.rows + [self.rows[0]]))

    def test_binary_exception_is_required_and_expires(self):
        row = copy.deepcopy(next(r for r in self.rows if r["id"] == "windmill"))
        del row["exception"]
        self.assertTrue(inventory.validate_component(ROOT, row, TODAY))
        row["exception"] = {"reason": "Temporary upstream image", "reviewed": "2026-11-01", "reviewBy": "2026-12-01"}
        self.assertTrue(inventory.validate_component(ROOT, row, TODAY))

    def test_binding_and_pin_validation(self):
        row = copy.deepcopy(next(r for r in self.rows if r["id"] == "documenso"))
        row["bindings"]["platform/documenso/image.nix"].append("missing source binding")
        self.assertTrue(inventory.validate_component(ROOT, row, TODAY))
        self.assertFalse(inventory.valid_value("sha256:bad", "digest"))
        self.assertFalse(inventory.valid_value("sha256-AA==", "sri"))
        self.assertFalse(inventory.valid_value("bad", "revision"))
        with self.assertRaises(ValueError):
            inventory.local_path(ROOT, "../outside")

    def test_nix_metadata_and_release_version_mismatch(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "release.json").write_text('{"node":"1.2.3"}')
            rows = [{"id": "node", "kind": "nixpkgs", "provenance": "fromSource",
                     "matches": {"file": "release.json", "field": "node"}}]
            metadata = {"node": {"version": "1.2.3", "provenance": ["fromSource"]}}
            self.assertEqual(inventory.validate_metadata(rows, metadata, root), [])
            metadata["node"]["provenance"] = ["binaryNativeCode"]
            self.assertTrue(inventory.validate_metadata(rows, metadata, root))
            metadata["node"] = {"version": "0.0.0", "provenance": ["fromSource"]}
            self.assertTrue(inventory.validate_metadata(rows, metadata, root))
            self.assertTrue(inventory.validate_metadata(rows, {}, root))


if __name__ == "__main__":
    unittest.main()
