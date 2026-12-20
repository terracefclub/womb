import importlib.util
import json
from pathlib import Path
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("windmill_source_audit", ROOT / "tools/windmill-source-audit.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


def report(kind, path, pairs, findings=()):
    return {
        "SchemaVersion": 2, "Trivy": {"Version": "0.77.0"},
        "Results": [{"Type": kind, "Target": path,
                     "Packages": [{"Name": n, "Version": v} for n, v in pairs],
                     "Vulnerabilities": findings}],
    }


class WindmillSourceAuditTests(unittest.TestCase):
    def test_exact_manifest_record(self):
        record = audit.file_record(b"hello\n")
        self.assertEqual(record, {
            "bytes": 6,
            "sha256": "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
            "gitBlob": "ce013625030ba8dba906f756967f9e9ca394464a",
        })

    def test_store_binding_rejects_unregistered_path(self):
        with tempfile.TemporaryDirectory() as path:
            with self.assertRaisesRegex(ValueError, "immutable Nix"):
                audit.store_identity(Path(path))

    def test_source_rejects_writable_and_linked_ancestors(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            folder = source / "nested"
            folder.mkdir()
            lock = folder / "Cargo.lock"
            lock.write_text("contents")
            lock.chmod(0o444)
            with self.assertRaisesRegex(ValueError, "linked or writable"):
                audit.read_source(source, "nested/Cargo.lock")
            folder.chmod(0o555)
            try:
                self.assertEqual(audit.read_source(source, "nested/Cargo.lock"), b"contents")
                (source / "linked").symlink_to(folder, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, "linked or writable"):
                    audit.read_source(source, "linked/Cargo.lock")
            finally:
                folder.chmod(0o755)

    def test_source_recipe_supplies_version_revision_and_must_match_output(self):
        with tempfile.TemporaryDirectory() as temp:
            recipe = Path(temp)
            source = Path("/nix/store/source")
            output = {"src": str(source), "version": "1.917.0", "rev": "a" * 40}
            with mock.patch.object(audit.subprocess, "run",
                                   return_value=SimpleNamespace(stdout=json.dumps(output))) as command:
                binding = audit.source_recipe(recipe, source)
                self.assertIn("--offline", command.call_args.args[0])
                self.assertIn("value.src.outPath", command.call_args.args[0][-1])
                self.assertEqual(binding, {"recipe": str(recipe.resolve()), "version": "v1.917.0",
                                           "revision": "a" * 40})
                with self.assertRaisesRegex(ValueError, "does not match Nix recipe"):
                    audit.source_recipe(recipe, Path("/nix/store/other"))

    def vendor_files(self):
        patch = "[patch.crates-io]\n"
        lock = "version = 4\n"
        files = {}
        for name, (version, _) in audit.VENDOR_CRATES.items():
            patch += f'{name} = {{ path = "vendor/{name}-{version}" }}\n'
            manifest = f'name = "{name}"\nversion = "{version}"\n'
            lock += f"\n[[package]]\n{manifest}"
            files[audit.VENDOR_MANIFESTS[name]] = f"[package]\n{manifest}".encode()
        return {**files, "backend/Cargo.toml": patch.encode(), "backend/Cargo.lock": lock.encode()}

    def test_vendored_projection_uses_all_registry_identities(self):
        projection, provenance = audit.vendor_projection(self.vendor_files())
        pkgs = tomllib.loads(projection.decode())["package"]
        self.assertEqual(len(pkgs), 7)
        for pkg in pkgs:
            name = pkg["name"]
            self.assertEqual((pkg["version"], pkg["checksum"]), audit.VENDOR_CRATES[name])
            self.assertEqual(pkg["source"], audit.release.CRATES_IO)
            self.assertEqual(provenance[name]["upstreamArchiveSha256"], pkg["checksum"])

    def test_vendored_scan_fails_closed_when_one_upstream_identity_is_omitted(self):
        lock = "windmill-vendored-cargo.Cargo.lock"
        projection, _ = audit.vendor_projection(self.vendor_files())
        pairs = [(name, version) for name, (version, _) in audit.VENDOR_CRATES.items()]
        data = report("cargo", "Cargo.lock", pairs[:-1])
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            with (
                mock.patch.object(audit.release, "scan_report", return_value=data),
                mock.patch.object(audit.release, "scan_inventory", return_value={"reportSha256": "report"}),
            ):
                part, summary = audit.supplemental(Path("/scanner"), out, out, {lock: projection}, "vendor")
        self.assertEqual(part, "windmill-vendored-cargo")
        self.assertTrue(summary["blocked"])
        self.assertEqual(audit.status([summary]), 2)
        self.assertEqual(summary["coverage"]["expected"], len(pairs))
        self.assertEqual(summary["coverage"]["covered"], len(pairs) - 1)
        self.assertEqual(summary["coverage"]["omitted"][0]["name"], pairs[-1][0])

    def test_vendored_projection_rejects_path_version_duplicate_and_registry_mismatches(self):
        cases = [
            ("backend/Cargo.toml", b"vendor/deno_fetch-", b"vendor/other-", "patch path"),
            (audit.VENDOR_MANIFESTS["deno_fetch"], b"0.283.0", b"0.0.0", "patch path"),
            ("backend/Cargo.lock", b"0.283.0", b"0.0.0", "exactly once"),
            ("backend/Cargo.lock", b'version = "0.283.0"',
             b'version = "0.283.0"\nsource = "registry+upstream"', "exactly once"),
            ("backend/Cargo.lock", b'version = "0.283.0"',
             b'version = "0.283.0"\n\n[[package]]\nname = "deno_fetch"\nversion = "0.1.0"',
             "exactly once"),
        ]
        for path, old, new, error in cases:
            with self.subTest(path=path, new=new):
                files = self.vendor_files()
                files[path] = files[path].replace(old, new, 1)
                with self.assertRaisesRegex(ValueError, error):
                    audit.vendor_projection(files)

    def test_codegen_lock_manifest_and_direct_dependency(self):
        manifest = {"dependencies": {"@hey-api/openapi-ts": "0.43.2"}}
        packages = {"": manifest, "node_modules/@hey-api/openapi-ts": {"version": "0.43.2"},
                    "node_modules/outer/node_modules/dep": {"version": "1.2.3"}}
        lock = {"lockfileVersion": 3, "packages": packages}
        read = lambda pkg: audit.npm_packages(json.dumps(lock).encode(), json.dumps(pkg).encode())
        self.assertEqual(read(manifest), {("@hey-api/openapi-ts", "0.43.2"), ("dep", "1.2.3")})
        with self.assertRaisesRegex(ValueError, "manifest mismatch"):
            read({"dependencies": {"@hey-api/openapi-ts": "0.0.0"}})
        del packages["node_modules/@hey-api/openapi-ts"]
        with self.assertRaisesRegex(ValueError, "missing direct"):
            read(manifest)

    def test_report_scope_missing_packages_and_invented_findings(self):
        lock = "package-lock.json"
        pair = ("codegen", "1.0.0")
        with self.assertRaisesRegex(ValueError, "scope"):
            audit.supplemental_coverage(report("npm", "other/" + lock, [pair]), "npm", lock, {pair})
        with self.assertRaisesRegex(ValueError, "unexpected supplemental package"):
            audit.supplemental_coverage(report("npm", lock, [("other", "1")]), "npm", lock, {pair})
        with self.assertRaisesRegex(ValueError, "finding does not match"):
            audit.supplemental_coverage(
                report("npm", lock, [pair], [{"PkgName": "other", "InstalledVersion": "1"}]),
                "npm", lock, {pair})
        self.assertEqual(audit.supplemental_coverage(report("npm", lock, []), "npm", lock, {pair}), {
            "expected": 1, "covered": 0, "omitted": [{"name": "codegen", "version": "1.0.0"}],
        })

    def test_cargo_source_collision_remains_blocked(self):
        pair = ("parser", "1.0.0")
        cargo = {pair: {"registry+demo": {}, "git+demo": {}}}
        found = audit.supplemental_coverage(report("cargo", "Cargo.lock", [pair]),
                                            "cargo", "Cargo.lock", {pair}, cargo)
        self.assertEqual((found["expected"], found["covered"]), (2, 0))
        self.assertEqual({entry["source"] for entry in found["omitted"]}, {"registry+demo", "git+demo"})

    def test_exit_code_prioritizes_missing_coverage(self):
        self.assertEqual(audit.status([{"blocked": False}]), 0)
        self.assertEqual(audit.status([{"blocked": True}]), 1)
        self.assertEqual(audit.status([{"blocked": True}, {"blocked": True, "coverageGap": "gap"}]), 2)

    def test_combined_evidence_preserves_primary_scope_and_supplemental_block(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args = SimpleNamespace(source=Path("/nix/store/source"), output=root / "audit",
                                   version="v1.917.0", revision="a" * 40, source_recipe=root)
            identity = {"path": str(args.source), "narHash": "sha256:test"}
            database = {"sha256": "db"}
            scanner = root / "scanner"
            scanner.write_text("scanner")
            source_files = {**{name: name.encode() for name in audit.FILES}, **self.vendor_files()}
            recipe = {"recipe": str(root), "version": args.version, "revision": args.revision}
            original = {"blocked": False, "coverage": {"npm": {}, "cargo": {}}}

            def primary(command, **kwargs):
                self.assertIn("--windmill-candidate", command)
                manifest = Path(command[command.index("--windmill-manifest") + 1])
                fingerprint = command[command.index("--windmill-manifest-sha256") + 1]
                self.assertEqual(fingerprint, audit.release.digest(manifest))
                self.assertEqual(set(json.loads(manifest.read_text())[args.version]["files"]),
                                 set(audit.FILES))
                path = args.output / "primary"
                path.mkdir()
                (path / "summary.json").write_text(json.dumps({
                    "database": database, "scanner": audit.release.digest(scanner),
                    "results": {"windmill-source": original},
                    "windmillSource": {
                        "version": args.version, "revision": args.revision, "binding": "candidate",
                        "manifestSha256": fingerprint,
                        "files": {name: audit.file_record(source_files[name])["sha256"]
                                  for name in audit.release.WINDMILL_FILES},
                    },
                }))
                return SimpleNamespace(returncode=0)

            with (
                mock.patch.object(audit, "store_identity", return_value=identity),
                mock.patch.object(audit, "source_recipe", return_value=recipe),
                mock.patch.object(audit, "read_source", side_effect=lambda source, name: source_files[name]),
                mock.patch.object(audit.subprocess, "run", side_effect=primary),
                mock.patch.object(audit.release, "pinned_scanner", return_value=scanner),
                mock.patch.object(audit.release, "database", return_value=database),
                mock.patch.object(audit, "supplemental", side_effect=[
                    ("windmill-codegen-npm", {"blocked": True}),
                    ("windmill-parser-wasm-cargo", {"blocked": False}),
                    ("windmill-vendored-cargo", {"blocked": False}),
                ]) as scan,
            ):
                self.assertEqual(audit.scan_source(args, root / "cache", database, recipe), 1)
                self.assertEqual([call.args[-1] for call in scan.call_args_list], ["npm", "cargo", "vendor"])
            summary = json.loads((args.output / "summary.json").read_text())
            self.assertEqual(summary["results"]["windmill-source"], original)
            self.assertTrue(summary["blocked"])

    def test_cli_fails_closed_on_bad_input(self):
        argv = ["audit", "--source", "/fake", "--cache", "/fake", "--output", "/fake",
                "--version", "v0.0.0", "--revision", "0" * 40]
        with mock.patch("sys.argv", argv), mock.patch("sys.stderr") as stderr:
            self.assertEqual(audit.main(), 2)
        self.assertIn("audit incomplete", "".join(str(call) for call in stderr.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
