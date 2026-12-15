import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

TOOL = Path(__file__).resolve().parents[2] / "tools/nix-runtime-closure"
loader = importlib.machinery.SourceFileLoader("closure", str(TOOL))
spec = importlib.util.spec_from_loader(loader.name, loader)
closure = importlib.util.module_from_spec(spec)
loader.exec_module(closure)


def path(char, name):
    return "/nix/store/" + char * 32 + "-" + name


A, B, C = path("a", "system"), path("b", "glibc-2.44-57"), path("c", "readline-8.3p3")


def graph():
    return {A: {"narSize": 10, "references": [A, B, C]},
            B: {"narSize": 20, "references": [C]},
            C: {"narSize": 30, "references": []}}


class ClosureTests(unittest.TestCase):
    def test_unique_and_inferred(self):
        report = closure.inventory(A, graph())
        self.assertEqual(report["totalNarBytes"], 60)
        self.assertEqual(report["uniquePaths"], 3)
        self.assertEqual(report["unknownPackagePaths"], 1)
        self.assertEqual(report["inferredPackages"], [
            {"name": "glibc", "version": "2.44-57", "count": 1},
            {"name": "readline", "version": "8.3p3", "count": 1}])
        self.assertNotIn("/nix/store", json.dumps(report))
        self.assertEqual(closure.validate(report), report)

    def test_drift(self):
        before = closure.inventory(A, graph())
        g = graph()
        del g[C]
        g[A]["references"] = [A, B]
        g[B]["references"] = []
        after = closure.inventory(A, g)
        delta = closure.diff(before, after)
        self.assertEqual(delta["narByteDelta"], -30)
        self.assertEqual(delta["removedIds"], [closure.identity(C)])
        self.assertEqual(delta["packageCountChanges"][0]["after"], 0)

    def test_incomplete_and_malformed(self):
        for modify in (
            lambda g: g.pop(C),
            lambda g: g[A].update(references=[B, B]),
            lambda g: g[A].update(narSize=True),
            lambda g: g[A].update(references=[]),
            lambda g: g[B].update(references=["/private/secret"]),
            lambda g: g[A].pop("references"),
        ):
            with self.subTest(modify=modify):
                g = graph()
                modify(g)
                with self.assertRaises(ValueError):
                    closure.inventory(A, g)

    def test_invalid_reports(self):
        r = closure.inventory(A, graph())
        r["totalNarBytes"] = 0
        with self.assertRaises(ValueError):
            closure.diff(r, r)
        with self.assertRaises(ValueError):
            closure.decode(b'{"a":1,"a":2}')

    def test_cli_redacts_errors(self):
        p = subprocess.run([sys.executable, str(TOOL), "inventory", "/secret/token"],
                           input=b'{"secret":', capture_output=True)
        self.assertEqual(p.returncode, 2)
        self.assertEqual(p.stdout, b"")
        self.assertNotIn(b"secret", p.stderr)


if __name__ == "__main__":
    unittest.main()
