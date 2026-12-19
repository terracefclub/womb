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
        coverage = audit.windmill_coverage(dest, {"Results": rows})
        self.assertEqual(coverage["cargo"], {"expected": 2, "covered": 1,
                                           "omitted": [{"name": "winresource", "version": "0.1.34"}]})
        self.assertEqual(coverage["npm"], {"expected": 1, "covered": 1, "omitted": []})
        for missing in (rows[:1], rows[1:], [dict(rows[0], Packages=[]), rows[1]]):
            coverage = audit.windmill_coverage(dest, {"Results": missing})
            self.assertTrue(any(item["omitted"] for item in coverage.values()))
        lock = dest / "backend/Cargo.lock"
        lock.write_text(lock.read_text().replace('name="winresource"', 'name="other"'))
        with self.assertRaisesRegex(ValueError, "incomplete Cargo lock graph"):
            audit.windmill_coverage(dest, {"Results": rows})

    def test_windmill_scan_preserves_sbom_on_coverage_gap(self):
        work = self.root / "work"
        target = work / "windmill-source"
        (target / "backend").mkdir(parents=True)
        (target / "frontend").mkdir()
        (target / "backend/Cargo.lock").write_text(
            '[[package]]\nname="winresource"\nversion="0.1.34"\nsource="registry+example"\n')
        (target / "backend/Cargo.toml").write_text('[package]\nname="example"\nversion="1"\n')
        (target / "frontend/package-lock.json").write_text(
            '{"lockfileVersion":3,"packages":{"node_modules/ws":{"version":"1"}}}')
        (target / "frontend/package.json").write_text('{"dependencies":{"ws":"1"}}')
        output = self.root / "scan.json"
        report = {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}, "Results": [
            {"Type": "npm", "Target": "frontend/package-lock.json",
             "Packages": [{"Name": "ws", "Version": "1"}]}]}

        def scanner(cmd, **kwargs):
            dest = Path(cmd[cmd.index("--output") + 1])
            dest.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [{}]}
                                       if "convert" in cmd else report))

        with mock.patch.object(subprocess, "run", side_effect=scanner):
            summary = audit.scan("scanner", work, self.root, "windmill-source", output)
        self.assertTrue(summary["blocked"])
        self.assertIn("coverageGap", summary)
        self.assertEqual(summary["coverage"]["cargo"]["omitted"],
                         [{"name": "winresource", "version": "0.1.34"}])
        self.assertTrue(output.with_suffix(".cdx.json").is_file())


if __name__ == "__main__":
    unittest.main()
