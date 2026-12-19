import hashlib
import importlib.util
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tarfile
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("audit", ROOT / "tools/release-audit.py")
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)


def report(part="web"):
    results = [{"Type": kind, "Target": path,
                "Packages": [{"Name": name, "Version": "1"} for name in names]}
               for (kind, path), names in audit.EXPECTED[part].items()]
    return {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}, "Results": results}


class ReleaseAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pin = {"node": "24.21.0", "revision": "a" * 40}

    def archive(self, part, extra=None):
        archive = self.root / (part + ".tgz")
        manifest = {"component": part, "revision": self.pin["revision"], "schemaVersion": 1,
                    "runtime": {"platform": "linux", "node": self.pin["node"], "arch": "x64",
                                "libc": "glibc"},
                    "files": {"bin/start": hashlib.sha256(b"test").hexdigest()}}
        with tarfile.open(archive, "w:gz") as tar:
            for name, data in (("./bin/start", b"test"), ("release.json", json.dumps(manifest).encode())):
                item = tarfile.TarInfo(name)
                item.mode = 0o6755
                item.size = len(data)
                tar.addfile(item, io.BytesIO(data))
            if extra:
                tar.addfile(extra)
        self.pin[part] = audit.digest(archive)
        return archive

    def test_unpack_preserves_binary_detection_without_special_bits(self):
        dest = self.root / "out"
        audit.unpack(self.archive("cms"), dest, "cms", self.pin)
        self.assertEqual((dest / "bin/start").stat().st_mode & 0o7777, 0o700)

    def test_hash_then_manifest_then_exact_files(self):
        archive = self.archive("web")
        with self.assertRaisesRegex(ValueError, "pin"):
            audit.unpack(archive, self.root / "a", "web", dict(self.pin, web="0" * 64))
        self.assertFalse((self.root / "a").exists())
        with self.assertRaisesRegex(ValueError, "manifest"):
            audit.unpack(archive, self.root / "b", "web", dict(self.pin, node="22"))
        with self.assertRaisesRegex(ValueError, "files"):
            audit.unpack(self.archive("web", tarfile.TarInfo("extra")), self.root / "c",
                         "web", self.pin)

    def test_unsafe_archive(self):
        for index, (path, kind) in enumerate([("../escape", tarfile.REGTYPE), ("/unsafe", tarfile.REGTYPE),
                                              ("sym", tarfile.SYMTYPE), ("hardlink", tarfile.LNKTYPE),
                                              ("fifo", tarfile.FIFOTYPE)]):
            item = tarfile.TarInfo(path)
            item.type = kind
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "unsafe"):
                audit.unpack(self.archive("cms", item), self.root / str(index), "cms", self.pin)

    def test_coverage_requires_each_lock_and_expected_packages(self):
        for part in audit.EXPECTED:
            data = report(part)
            self.assertFalse(audit.summarize(part, data)["blocked"])
            data["Results"][0]["Packages"].pop()
            with self.assertRaisesRegex(ValueError, "coverage"):
                audit.summarize(part, data)
            data["Results"] = []
            with self.assertRaisesRegex(ValueError, "coverage"):
                audit.summarize(part, data)
        with self.assertRaises(ValueError):
            audit.summarize("web", dict(report(), SchemaVersion=1))

    def test_dedup_worst_severity_unfixed_and_embedded_go(self):
        data = report("cms")
        v = {"PkgName": "stdlib", "VulnerabilityID": "TEST-1", "InstalledVersion": "1",
             "Severity": "MEDIUM", "FixedVersion": "2"}
        data["Results"].append({"Type": "gobinary", "Target": "compiler",
                                "Packages": [{"Name": "main"}, {"Name": "stdlib", "Version": "1"}],
                                "Vulnerabilities": [v, dict(v, Severity="CRITICAL", FixedVersion=""),
                                                    dict(v, InstalledVersion="0", Severity="HIGH", FixedVersion="")]})
        result = audit.summarize("cms", data)
        self.assertTrue(result["blocked"])
        self.assertEqual(result["fixable"], 1)
        self.assertEqual(result["findings"], dict(CRITICAL=1, HIGH=1, MEDIUM=0, LOW=0, UNKNOWN=0))

    def test_triage_counts_each_identity_once_and_preserves_uncertainty(self):
        data = report()
        finding = {"VulnerabilityID": "TEST-1", "PkgName": "private-name", "InstalledVersion": "1",
                   "Severity": "MEDIUM", "FixedVersion": "2"}
        data["Results"].extend([
            {"Type": "os", "Target": "os", "Class": "os-pkgs", "Vulnerabilities": [
                finding, finding, dict(finding, InstalledVersion="0", Severity="HIGH", FixedVersion=" ")]},
            {"Type": "node-pkg", "Target": "module", "Class": "lang-pkgs", "Vulnerabilities": [
                dict(finding, Severity="CRITICAL", FixedVersion=""), dict(finding, PkgName="different")]},
            {"Type": "other", "Target": "redacted", "Class": "unrecognized", "Vulnerabilities": [
                dict(finding, VulnerabilityID="TEST-2", Severity="HIGH")]},
        ])
        result = audit.summarize("web", data)
        self.assertTrue(result["blocked"])
        self.assertEqual(result["fixable"], 3)
        self.assertEqual(result["fixableHighOrCritical"], 2)
        self.assertEqual(result["byPackageClass"], {
            "os": dict(total=1, fixable=0, highOrCritical=1, fixableHighOrCritical=0),
            "language": dict(total=1, fixable=1, highOrCritical=0, fixableHighOrCritical=0),
            "mixed": dict(total=1, fixable=1, highOrCritical=1, fixableHighOrCritical=1),
            "unknown": dict(total=1, fixable=1, highOrCritical=1, fixableHighOrCritical=1),
        })
        for text in ("private-name", "redacted", "TEST-1", "unrecognized"):
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual(audit.summarize("web", report())["byPackageClass"], {})
        data["Results"].reverse()
        self.assertEqual(result, audit.summarize("web", data))

    def test_malformed_fix_or_identity_cannot_count_as_patchable(self):
        for key, value in (("PkgName", 42), ("InstalledVersion", " "), ("FixedVersion", ["2"])):
            data = report()
            finding = dict(VulnerabilityID="TEST-1", PkgName="package", InstalledVersion="1", Severity="HIGH")
            data["Results"][0]["Vulnerabilities"] = [finding | {key: value}]
            with self.subTest(key=key), self.assertRaises(ValueError):
                audit.summarize("web", data)

    def test_markers_alone_cannot_hide_runtime_or_source_omissions(self):
        data = report("web")
        pkg = self.root / "node_modules/ws/package.json"
        pkg.parent.mkdir(parents=True)
        pkg.write_text('{"name":"ws","version":"8"}')
        with self.assertRaisesRegex(ValueError, "Node package"):
            audit.verify_coverage("web", self.root, data)
        data["Results"][0]["Packages"].append({"Name": "ws", "Version": "8"})
        audit.verify_coverage("web", self.root, data)
        exe = self.root / "compiler"
        exe.write_bytes(b"ELF\xff Go buildinf:")
        exe.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "Go executable"):
            audit.verify_coverage("web", self.root, data)
        data["Results"].append({"Type": "gobinary", "Target": "compiler",
                                "Packages": [{"Name": "stdlib", "Version": "1.25"}]})
        audit.verify_coverage("web", self.root, data)
        (self.root / "web").mkdir()
        (self.root / "web/package.json").write_text('{"devDependencies":{"missing":"1"}}')
        with self.assertRaisesRegex(ValueError, "Bun"):
            audit.verify_coverage("source", self.root, report("source"))

    def test_images_reject_wrong_archive_before_invoking_scanner(self):
        archive = self.root / "invalid"
        archive.write_bytes(b"not an image")
        with mock.patch.object(audit.shutil, "disk_usage", return_value=mock.Mock(free=1)):
            with self.assertRaisesRegex(ValueError, "space"):
                audit.image_input("documenso", archive, self.root)
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "regular"):
            audit.image_input("documenso", fifo, self.root)
        with mock.patch.object(audit.shutil, "disk_usage", return_value=mock.Mock(free=2**35)):
            with self.assertRaisesRegex(ValueError, "archive"):
                audit.image_input("documenso", archive, self.root)

    def test_image_platform_layers_os_and_application_are_required(self):
        tag = "ghcr.io/example:1"
        meta = {"ImageConfig": {"os": "linux", "architecture": "amd64", "rootfs": {"diff_ids": ["a"]}},
                "OS": {"Family": "alpine"}, "RepoTags": [tag], "ImageID": "sha256:" + "a" * 64,
                "DiffIDs": ["a"], "Layers": [{}]}
        os_packages = {"Class": "os-pkgs", "Type": "alpine", "Packages": [{"Name": "musl", "Version": "1"}]}
        service = {"Type": "node-pkg", "Class": "lang-pkgs", "Packages": [
            {"Name": "@documenso/" + n, "FilePath": "app/packages/" + n + "/package.json", "Version": "1"}
            for n in ("signing", "auth")]}
        data = {"Metadata": meta, "ArtifactType": "container_image", "Results": [os_packages, service]}
        audit.verify_image("documenso", data, tag)
        for update in ({"DiffIDs": ["b"]}, {"Layers": []}, {"RepoTags": ["other"]},
                       {"ImageConfig": dict(meta["ImageConfig"], architecture="arm64")}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                audit.verify_image("documenso", dict(data, Metadata=meta | update), tag)
        for results in ([service], [os_packages], []):
            with self.assertRaises(ValueError):
                audit.verify_image("documenso", dict(data, Results=results), tag)

        tools = dict(service, Packages=[{"Name": name} for name in ("windmill-cli", "windmill-client")])
        rust = {"Type": "rustbinary", "Target": "usr/bin/uv", "Class": "lang-pkgs",
                "Packages": [{"Name": "serde", "Version": "1"}]}
        data["Results"] = [os_packages, tools, rust]
        self.assertFalse(audit.verify_image("windmill", data, tag))
        rust["Target"] = "usr/bin/windmill"
        self.assertTrue(audit.verify_image("windmill", data, tag))

    def test_database_age_and_schema(self):
        cache = self.root / "db"
        cache.mkdir()
        (cache / "trivy.db").write_bytes(b"db")
        now = datetime.now(timezone.utc)
        for age, version in ((49, 2), (-1, 2), (1, 3), (48, 2)):
            meta = {"Version": version, "UpdatedAt": (now - timedelta(hours=age)).isoformat()}
            (cache / "metadata.json").write_text(json.dumps(meta))
            if age == 48:
                self.assertEqual(audit.database(self.root, now)["sha256"], audit.digest(cache / "trivy.db"))
            else:
                with self.subTest(age=age), self.assertRaises(ValueError):
                    audit.database(self.root, now)

    def test_scanner_error_is_not_clean(self):
        with mock.patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "test")) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                audit.scan("scanner", self.root, self.root, "cms", self.root / "out")
            self.assertIn("rootfs", run.call_args.args[0])
            self.assertEqual(set(run.call_args.kwargs["env"]), {"HOME", "PATH"})

    def test_source_blobs_from_exact_revision(self):
        with mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout=b"tracked")) as run:
            audit.sources(self.root, self.pin["revision"], self.root / "src")
            self.assertEqual(run.call_count, 4)
            self.assertEqual((self.root / "src/web/bun.lock").read_bytes(), b"tracked")
            for call in run.call_args_list:
                self.assertTrue(call.args[0][-1].startswith("a" * 40 + ":"))
                self.assertIn("--no-replace-objects", call.args[0])
            with self.assertRaises(ValueError):
                audit.sources(self.root, "HEAD", self.root / "other")

    def test_windmill_manifest_binding_and_coverage(self):
        source = self.root / "export"
        contents = {
            "backend/Cargo.lock": b'[[package]]\nname="serde"\nversion="1.0.0"\nsource="registry+example"\ndependencies=["winresource"]\n[[package]]\nname="winresource"\nversion="0.1.34"\nsource="registry+example"\n',
            "backend/Cargo.toml": b'[package]\nname="example"\nversion="1.0.0"\n',
            "frontend/package-lock.json": b'{"lockfileVersion":3,"packages":{"":{},"node_modules/ws":{"version":"1"}}}',
            "frontend/package.json": b'{"dependencies":{"ws":"1"}}',
        }
        files = {}
        for name, data in contents.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            files[name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                           "gitBlob": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()}
        version = "v1.861.0"
        revision = "a" * 40
        manifest = self.root / "manifest"
        manifest.write_text(json.dumps({version: {"commit": revision, "files": files}}))
        sha = audit.digest(manifest)
        dest = self.root / "windmill-source"
        bound = audit.windmill_sources(source, manifest, sha, version, revision, False, dest)
        self.assertEqual(bound["binding"], "pinned-version")
        with self.assertRaises(ValueError):
            audit.windmill_sources(source, manifest, "0" * 64, version, revision, False, dest)
        with self.assertRaises(ValueError):
            audit.windmill_sources(source, manifest, sha, version, "b" * 40, False, dest)
        (source / "backend/Cargo.lock").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            audit.windmill_sources(source, manifest, sha, version, revision, False, dest)
        rows = [{"Type": "cargo", "Target": "backend/Cargo.lock",
                 "Packages": [{"Name": "serde", "Version": "1.0.0"}]},
                {"Type": "npm", "Target": "frontend/package-lock.json",
                 "Packages": [{"Name": "ws", "Version": "1"}]}]
        lock = dest / "backend/Cargo.lock"
        cargo = audit.cargo_lock_packages(lock.read_bytes())
        coverage = audit.windmill_coverage(dest, {"Results": rows}, cargo)
        self.assertEqual(coverage["cargo"], {"expected": 2, "covered": 1,
                                           "omitted": [{"name": "winresource", "version": "0.1.34"}]})
        self.assertEqual(coverage["npm"], {"expected": 1, "covered": 1, "omitted": []})
        for missing in (rows[:1], rows[1:], [dict(rows[0], Packages=[]), rows[1]]):
            coverage = audit.windmill_coverage(dest, {"Results": missing}, cargo)
            self.assertTrue(any(item["omitted"] for item in coverage.values()))
        lock.write_text(lock.read_text().replace('name="winresource"', 'name="other"'))
        with self.assertRaisesRegex(ValueError, "incomplete or ambiguous Cargo lock graph"):
            audit.cargo_lock_packages(lock.read_bytes())

    def windmill_fixture(self, *, extra_lock=""):
        work = self.root / "work"
        target = work / "windmill-source"
        contents = {
            "backend/Cargo.lock":
                '[[package]]\nname="serde"\nversion="1"\nsource="registry+example"\n'
                '[[package]]\nname="winresource"\nversion="0.1.34"\nsource="registry+example"\n' + extra_lock,
            "backend/Cargo.toml":
                '[package]\nname="example"\nversion="1"\n[dependencies]\nserde="1"\n'
                '[target.\'cfg(windows)\'.build-dependencies]\nwinresource="0.1.34"\n',
            "frontend/package-lock.json": '{"lockfileVersion":3,"packages":{"node_modules/ws":{"version":"1"}}}',
            "frontend/package.json": '{"dependencies":{"ws":"1"}}',
        }
        for name, data in contents.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data)
        binding = {"files": {name: audit.digest(target / name) for name in contents}}
        cache = self.root / "cache"
        (cache / "db").mkdir(parents=True)
        (cache / "db/trivy.db").write_bytes(b"snapshot")
        (cache / "db/metadata.json").write_text(json.dumps(
            {"Version": 2, "UpdatedAt": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
        ))
        snapshot = audit.database(cache, datetime.now(timezone.utc))
        return work, target, binding, cache, snapshot

    def test_windmill_scan_combines_advisories_without_masking_either_scope(self):
        work, source, binding, cache, snapshot = self.windmill_fixture()
        output = self.root / "windmill-source.json"
        supplemental_output = self.root / "windmill-cargo-lock.json"
        header = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}}
        serde, winresource = {"Name": "serde", "Version": "1"}, {"Name": "winresource", "Version": "0.1.34"}
        primary_issue = {"VulnerabilityID": "GHSA-primary", "PkgName": "serde", "InstalledVersion": "1",
                         "Severity": "HIGH", "FixedVersion": "2"}
        supplemental_issue = {"VulnerabilityID": "GHSA-supplemental", "PkgName": "winresource",
                              "InstalledVersion": "0.1.34", "Severity": "CRITICAL"}
        primary = {**header, "Results": [
            {"Type": "cargo", "Target": "backend/Cargo.lock", "Class": "lang-pkgs",
             "Packages": [serde], "Vulnerabilities": [primary_issue]},
            {"Type": "npm", "Target": "frontend/package-lock.json", "Packages": [{"Name": "ws", "Version": "1"}]},
        ]}
        supplemental = {**header, "Results": [
            {"Type": "cargo", "Target": "Cargo.lock", "Class": "lang-pkgs",
             "Packages": [serde, winresource],
             "Vulnerabilities": [{**primary_issue, "Severity": "LOW", "FixedVersion": ""}, supplemental_issue]},
        ]}
        scans = []

        def scanner(cmd, **kwargs):
            dest = Path(cmd[cmd.index("--output") + 1])
            if "convert" in cmd:
                dest.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [{}]}))
                return
            self.assertEqual(cmd[cmd.index("--cache-dir") + 1], cache)
            self.assertIn("--offline-scan", cmd)
            self.assertIn("--skip-db-update", cmd)
            self.assertIn("--skip-java-db-update", cmd)
            scans.append(cmd[-1])
            if cmd[-1] == "windmill-cargo-lock":
                lock = work / cmd[-1] / "Cargo.lock"
                self.assertEqual(list(lock.parent.iterdir()), [lock])
                self.assertEqual(lock.read_bytes(), (source / "backend/Cargo.lock").read_bytes())
                dest.write_text(json.dumps(supplemental))
            else:
                self.assertTrue((source / "backend/Cargo.toml").is_file())
                dest.write_text(json.dumps(primary))

        with mock.patch.object(subprocess, "run", side_effect=scanner):
            summary = audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        self.assertEqual(scans, ["windmill-source", "windmill-cargo-lock"])
        self.assertTrue(summary["blocked"])
        self.assertNotIn("coverageGap", summary)
        self.assertEqual(summary["coverage"]["cargo"], {"expected": 2, "covered": 2, "omitted": []})
        self.assertEqual(summary["findings"], {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0})
        self.assertEqual(summary["byPackageClass"]["language"]["fixableHighOrCritical"], 1)
        self.assertEqual(json.loads(output.read_text()), primary)
        self.assertEqual(json.loads(supplemental_output.read_text()), supplemental)
        self.assertEqual(summary["supplementalCargo"], {
            "lockSha256": binding["files"]["backend/Cargo.lock"], "database": snapshot,
            "reportSha256": audit.digest(supplemental_output),
            "sbomSha256": audit.digest(supplemental_output.with_suffix(".cdx.json")),
        })

    def test_windmill_scan_keeps_additional_missing_packages_blocked(self):
        work, _, binding, cache, snapshot = self.windmill_fixture(extra_lock=
            '[[package]]\nname="extra"\nversion="1"\nsource="registry+example"\n')
        output = self.root / "windmill-source.json"
        header = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}}
        reports = [
            {**header, "Results": [{"Type": "cargo", "Target": "backend/Cargo.lock",
                                    "Packages": [{"Name": "serde", "Version": "1"}]}]},
            {**header, "Results": [{"Type": "cargo", "Target": "Cargo.lock",
                                    "Packages": [{"Name": "winresource", "Version": "0.1.34"}]}]},
        ]
        with mock.patch.object(audit, "scan_report", side_effect=reports), \
             mock.patch.object(audit, "scan_inventory", return_value={}):
            summary = audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        self.assertTrue(summary["blocked"])
        self.assertIn("coverageGap", summary)
        self.assertEqual(summary["coverage"]["cargo"]["omitted"], [{"name": "extra", "version": "1"}])
        self.assertEqual(summary["coverage"]["npm"]["omitted"], [{"name": "ws", "version": "1"}])

    def test_windmill_scan_rejects_changed_sources_and_invalid_advisory_snapshots(self):
        work, source, binding, cache, snapshot = self.windmill_fixture()
        output = self.root / "windmill-source.json"
        primary = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}, "Results": []}
        lock = source / "backend/Cargo.lock"
        original = lock.read_bytes()
        lock.write_bytes(original.replace(b"registry+example", b"registry+other"))
        with mock.patch.object(audit, "scan_report") as scans, \
             self.assertRaisesRegex(ValueError, "verified Windmill source changed"):
            audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        scans.assert_not_called()
        lock.write_bytes(original)

        def change_supplemental_lock(scanner, path, cache, part, output):
            if part == "windmill-cargo-lock":
                (path / part / "Cargo.lock").write_bytes(original.replace(b"registry+example", b"registry+other"))
            return primary

        with mock.patch.object(audit, "scan_report", side_effect=change_supplemental_lock), \
             mock.patch.object(audit, "scan_inventory", return_value={}), \
             self.assertRaisesRegex(ValueError, "supplemental Cargo lock changed"):
            audit.scan_windmill("scanner", work, cache, output, binding, snapshot)

        (cache / "db/trivy.db").write_bytes(b"other snapshot")
        with mock.patch.object(audit, "scan_report", return_value=primary) as scans, \
             mock.patch.object(audit, "scan_inventory", return_value={}), \
             self.assertRaisesRegex(ValueError, "database changed before supplemental scan"):
            audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        self.assertEqual(scans.call_count, 1)
        (cache / "db/metadata.json").write_text(json.dumps(
            {"Version": 2, "UpdatedAt": (datetime.now(timezone.utc) - timedelta(hours=49)).isoformat()}
        ))
        with mock.patch.object(audit, "scan_report", return_value=primary) as scans, \
             mock.patch.object(audit, "scan_inventory", return_value={}), \
             self.assertRaisesRegex(ValueError, "database is stale"):
            audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        self.assertEqual(scans.call_count, 1)

    def test_windmill_supplement_rejects_unlocked_packages_and_advisories(self):
        _, target, _, _, _ = self.windmill_fixture()
        locked = audit.cargo_lock_packages((target / "backend/Cargo.lock").read_bytes())
        report = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}, "Results": []}
        result = {"Type": "cargo", "Target": "Cargo.lock", "Packages": [{"Name": "winresource", "Version": "0.1.34"}]}
        with self.assertRaisesRegex(ValueError, "unexpected supplemental Cargo package"):
            audit.windmill_cargo_row({**report, "Results": [{**result, "Packages": [
                {"Name": "winresource", "Version": "0.1.35"}]}]}, "windmill-cargo-lock", locked)
        with self.assertRaisesRegex(ValueError, "supplemental finding does not match inventory"):
            audit.windmill_cargo_row({**report, "Results": [{**result, "Vulnerabilities": [
                {"PkgName": "other", "InstalledVersion": "1"}]}]}, "windmill-cargo-lock", locked)
        with self.assertRaisesRegex(ValueError, "unexpected supplemental Cargo scope"):
            audit.windmill_cargo_row({**report, "Results": [{**result, "Type": "npm"}]}, "windmill-cargo-lock", locked)
        with self.assertRaisesRegex(ValueError, "unsupported scanner or report version"):
            audit.windmill_cargo_row({**report, "SchemaVersion": 1, "Results": [result]}, "windmill-cargo-lock", locked)

    def test_cargo_graph_rejects_duplicate_identities_and_unresolved_source_references(self):
        crate = '[[package]]\nname="dep"\nversion="1"\nsource=%s\n'
        lock = crate % '"registry+a"' + crate % '"git+https://example.test/dep#abc"'
        project = '[[package]]\nname="project"\nversion="1"\ndependencies=[%s]\n'
        with self.assertRaisesRegex(ValueError, "duplicate Cargo package identity"):
            audit.cargo_lock_packages((lock + crate % '"registry+a"').encode())
        for dep in ("dep", "dep 1", "dep 1 (registry+b)", "dep 1 (git+https://example.test/other)"):
            with self.subTest(dep=dep), self.assertRaisesRegex(ValueError, "incomplete or ambiguous Cargo lock graph"):
                audit.cargo_lock_packages((lock + project % json.dumps(dep)).encode())
        audit.cargo_lock_packages((lock + project % '"dep 1 (git+https://example.test/dep)"').encode())

    def test_windmill_scan_qualifies_crates_io_but_keeps_same_version_git_blocked(self):
        git_locator = "git+https://example.test/rust-postgres?rev=" + "a" * 40
        git_source = git_locator + "#" + "a" * 40
        crate = {"name": "postgres-native-tls", "version": "0.5.3", "source": audit.CRATES_IO,
                 "checksum": "b" * 64}
        extra = ('[[package]]\n' + ''.join(f'{key} = "{value}"\n' for key, value in crate.items())
                 + 'dependencies = ["serde"]\n'
                 '[[package]]\nname="postgres-native-tls"\nversion="0.5.3"\n'
                 f'source="{git_source}"\ndependencies=["winresource"]\n'
                 '[[package]]\nname="project"\nversion="1"\n'
                 f'dependencies=["postgres-native-tls 0.5.3 ({git_locator})"]\n')
        work, source, binding, cache, snapshot = self.windmill_fixture(extra_lock=extra)
        output = self.root / "windmill-source.json"
        header = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}}
        collision = {"Name": crate["name"], "Version": crate["version"]}
        registry_issue = {"VulnerabilityID": "GHSA-1", "PkgName": crate["name"], "InstalledVersion": crate["version"],
                          "Severity": "HIGH", "FixedVersion": "0.5.4"}
        full_issue = {**registry_issue, "VulnerabilityID": "GHSA-2", "Severity": "CRITICAL", "FixedVersion": ""}
        packages = [{"Name": "serde", "Version": "1"}, {"Name": "winresource", "Version": "0.1.34"}]
        cargo_row = {"Type": "cargo", "Target": "Cargo.lock", "Class": "lang-pkgs"}
        primary = {**header, "Results": [
            {**cargo_row, "Target": "backend/Cargo.lock", "Packages": [*packages, collision]},
            {"Type": "npm", "Target": "frontend/package-lock.json", "Packages": [{"Name": "ws", "Version": "1"}]},
        ]}
        full = {**header, "Results": [{**cargo_row, "Packages": [*packages, collision, collision],
                                      "Vulnerabilities": [full_issue]}]}
        projected = {**header, "Results": [{**cargo_row, "Packages": [collision], "Vulnerabilities": [registry_issue]}]}
        project_part = "windmill-cargo-crates-io"
        scans = []

        def scanner(cmd, **kwargs):
            dest = Path(cmd[cmd.index("--output") + 1])
            if "convert" in cmd:
                dest.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [{}]}))
                return
            part = cmd[-1]
            self.assertEqual(cmd[cmd.index("--cache-dir") + 1], cache)
            self.assertIn("--offline-scan", cmd)
            scans.append(part)
            if part == project_part:
                lock = work / part / "Cargo.lock"
                self.assertEqual(list(lock.parent.iterdir()), [lock])
                self.assertEqual(tomllib.loads(lock.read_text())["package"], [crate])
            if part == "windmill-cargo-lock":
                self.assertEqual((work / part / "Cargo.lock").read_bytes(), (source / "backend/Cargo.lock").read_bytes())
            dest.write_text(json.dumps({"windmill-source": primary, "windmill-cargo-lock": full, project_part: projected}[part]))

        with mock.patch.object(subprocess, "run", side_effect=scanner):
            summary = audit.scan_windmill("scanner", work, cache, output, binding, snapshot)
        self.assertEqual(scans, ["windmill-source", "windmill-cargo-lock", project_part])
        self.assertTrue(summary["blocked"])
        self.assertIn("coverageGap", summary)
        self.assertEqual(summary["coverage"]["cargo"], {"expected": 4, "covered": 3,
                         "omitted": [{"name": crate["name"], "version": crate["version"], "source": git_source}]})
        self.assertEqual(summary["findings"], {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0})
        self.assertEqual(summary["cratesIoCargo"], {
            "lockSha256": binding["files"]["backend/Cargo.lock"], "database": snapshot,
            "projectionSha256": audit.digest(self.root / (project_part + ".Cargo.lock")),
            "reportSha256": audit.digest(self.root / (project_part + ".json")),
            "sbomSha256": audit.digest(self.root / (project_part + ".cdx.json")),
        })

    def test_windmill_source_blind_inventory_credits_neither_colliding_source(self):
        extra = (f'[[package]]\nname="winresource"\nversion="0.1.34"\nsource="{audit.CRATES_IO}"\n'
                 'checksum="malformed"\n')
        work, _, binding, cache, snapshot = self.windmill_fixture(extra_lock=extra)
        header = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}}
        row = {"Type": "cargo", "Target": "Cargo.lock", "Packages": [
            {"Name": "serde", "Version": "1"}, {"Name": "winresource", "Version": "0.1.34"}]}
        reports = [
            {**header, "Results": [{**row, "Target": "backend/Cargo.lock"},
                                   {"Type": "npm", "Target": "frontend/package-lock.json", "Packages": [{"Name": "ws", "Version": "1"}]}]},
            {**header, "Results": [row]},
        ]
        with mock.patch.object(audit, "scan_report", side_effect=reports) as scans, \
             mock.patch.object(audit, "scan_inventory", return_value={}):
            summary = audit.scan_windmill("scanner", work, cache, self.root / "windmill-source.json", binding, snapshot)
        self.assertEqual(scans.call_count, 2)
        self.assertTrue(summary["blocked"])
        self.assertIn("coverageGap", summary)
        self.assertNotIn("cratesIoCargo", summary)
        self.assertEqual(summary["coverage"]["cargo"], {"expected": 3, "covered": 1, "omitted": [
            {"name": "winresource", "version": "0.1.34", "source": "registry+example"},
            {"name": "winresource", "version": "0.1.34", "source": audit.CRATES_IO},
        ]})


if __name__ == "__main__":
    unittest.main()
