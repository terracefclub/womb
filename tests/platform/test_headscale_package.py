"""Offline checks for the local Headscale source recipe and its bindings."""
import base64
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]


class HeadscalePackageTests(unittest.TestCase):
    def test_source_and_vendor_pins_are_sha256(self):
        recipe = (ROOT / "platform/headscale-package.nix").read_text()
        for field in ("hash", "vendorHash"):
            values = re.findall(r'\b' + field + r'\s*=\s*"([^"]+)"\s*;', recipe)
            self.assertEqual(len(values), 1, field)
            self.assertTrue(values[0].startswith("sha256-"))
            self.assertEqual(len(base64.b64decode(values[0][7:], validate=True)), 32)

    def test_source_tag_and_build_use_the_single_version(self):
        recipe = (ROOT / "platform/headscale-package.nix").read_text()
        self.assertEqual(len(re.findall(r'\bversion\s*=\s*"[0-9]+\.[0-9]+\.[0-9]+"\s*;', recipe)), 1)
        self.assertIn('tag = "v${finalAttrs.version}";', recipe)
        self.assertIn("pkgs.buildGo127Module", recipe)
        self.assertIn('repo = "headscale";', recipe)
        self.assertIn("pkgs.fetchFromGitHub", recipe)

    def test_relay_and_inventory_select_the_same_recipe(self):
        for path in ("platform/relay.nix", "platform/source-inventory.nix"):
            with self.subTest(path=path):
                self.assertIn("import ./headscale-package.nix", (ROOT / path).read_text())

    def test_source_inventory_forces_local_derivation_evaluation(self):
        inventory = re.sub(r"\s+", "", (ROOT / "platform/source-inventory.nix").read_text())
        self.assertIn('builtins.seq(ifentry.id=="headscale"thenpackage.drvPathelsenull)', inventory)


if __name__ == "__main__":
    unittest.main()
