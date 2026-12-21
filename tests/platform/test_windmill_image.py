"""Synthetic Docker-save streams. No artifacts are extracted or executed."""
import gzip
import hashlib
import io
import json
from pathlib import Path
import runpy
import tarfile
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[2] / "tools"
audit = runpy.run_path(str(HERE / "check-windmill-image.py"))
APP = "/nix/store/" + "0" * 32 + "-windmill-1.917.0"
VERSION = "1.917.0"
REV = "f" * 40
ELF = APP + "/bin/.windmill-wrapped"
WRAPPER = APP + "/bin/windmill"
PAYLOADS = {ELF: b"\x7fELFsynthetic", WRAPPER: b"#!/bin/sh\n"}
TARGETS = {path[1:]: hashlib.sha256(content).hexdigest() for path, content in PAYLOADS.items()}
LABEL = "org.opencontainers.image."


def archive(entries, format=tarfile.PAX_FORMAT):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=format) as tar:
        for name, kind, content in entries:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.mode = 0o755
            if kind == tarfile.REGTYPE:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            else:
                if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                    info.linkname = content
                tar.addfile(info)
    return buffer.getvalue()


def directory(name):
    return name, tarfile.DIRTYPE, None


def regular(name, value):
    return name, tarfile.REGTYPE, value


def image(layers, *, alter_config=None, alter_manifest=None, alter_outer=None):
    layer_names = [hashlib.sha256(layer).hexdigest() for layer in layers]
    config = {
        "os": "linux", "architecture": "amd64",
        "config": {"Cmd": [WRAPPER], "WorkingDir": "/usr/src/app", "User": "44123:44123",
                   "ExposedPorts": {"8000/tcp": {}},
                   "Env": [f"PATH={APP}/bin", "HOME=/tmp", "TZ=Etc/UTC", f"TZDIR={APP}/share/zoneinfo",
                           f"SSL_CERT_FILE={APP}/etc/ssl/certs/ca-bundle.crt"],
                   "Labels": {LABEL + "source": "https://github.com/windmill-labs/windmill",
                              LABEL + "version": VERSION, LABEL + "revision": REV}},
        "rootfs": {"type": "layers", "diff_ids": ["sha256:" + digest for digest in layer_names]},
    }
    if alter_config:
        alter_config(config)
    config_bytes = json.dumps(config).encode()
    config_name = hashlib.sha256(config_bytes).hexdigest() + ".json"
    manifest = {"Config": config_name, "RepoTags": [f"terrace/windmill:{VERSION}"],
                "Layers": [name + "/layer.tar" for name in layer_names]}
    if alter_manifest:
        alter_manifest(manifest)
    outer = [regular(name + "/layer.tar", layer) for name, layer in zip(layer_names, layers)]
    outer += [regular(config_name, config_bytes), regular("manifest.json", json.dumps([manifest]).encode())]
    if alter_outer:
        alter_outer(outer)
    return archive(outer)


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "image.tar"
        self.store = [directory("/nix"), directory("/nix/store")]
        self.layer = archive(self.store + [directory(APP), directory(APP + "/bin")]
                             + [regular(path, data) for path, data in PAYLOADS.items()])
        self.custom = archive([directory("./"), directory("./usr"), directory("./usr/bin"), directory("./usr/src"), directory("./usr/src/app"),
                               ("./usr/bin/env", tarfile.SYMTYPE, APP + "/bin/env")],
                              format=tarfile.GNU_FORMAT)

    def verify(self, body):
        self.path.write_bytes(body)
        return audit["verify_archive"](self.path, APP, VERSION, REV, TARGETS)

    def invalid(self, body):
        with self.assertRaises((ValueError, EOFError, tarfile.TarError)):
            self.verify(body)

    def test_valid_plain_and_gzip_with_repeated_store_dirs(self):
        store = archive(self.store + [regular("/nix/store/other", b"independent")])
        raw = image([self.layer, store, self.custom])
        for container in [raw, gzip.compress(raw)]:
            with self.subTest():
                receipt = self.verify(container)
                self.assertEqual(receipt["archiveSha256"], hashlib.sha256(container).hexdigest())
                self.assertEqual(receipt["elfSha256"], TARGETS[ELF[1:]])

    def test_archive_matches_realized_outputs_and_rejects_undeclared_tools(self):
        sibling = "/nix/store/" + "b" * 32 + "-tzdata-2026f-bin"
        for extra, runtime in (([], {APP, sibling}), ([directory(sibling)], {APP}),
                               ([regular(APP + "/bin/sqlite3", b"shell")], {APP})):
            self.path.write_bytes(image([self.layer, archive(extra), self.custom]))
            with self.assertRaises(ValueError):
                audit["verify_archive"](self.path, APP, VERSION, REV, TARGETS, runtime)
        self.path.write_bytes(image([self.layer, self.custom]))
        receipt = audit["verify_archive"](self.path, APP, VERSION, REV, TARGETS, {APP})
        self.assertEqual(receipt["runtimePaths"], 1)
        self.assertEqual(receipt["runtimePathsSha256"], hashlib.sha256((APP + "\n").encode()).hexdigest())

    def test_closure_requires_exact_patched_libc_and_tls_paths(self):
        prefix = "/nix/store/" + "c" * 32 + "-"
        root, ssl = prefix + "runtime", prefix + "openssl-3.5.10"
        libc = prefix + "glibc-2.44-79"
        original = "/nix/store/" + "d" * 32 + "-glibc-2.44-79"
        twin = "/nix/store/" + "d" * 32 + "-openssl-3.5.10"
        with patch("subprocess.run") as run:
            run.return_value.stdout = "\n".join([root, APP, ssl, libc])
            self.assertEqual(audit["runtime_paths"](root, APP, libc), {APP, ssl, libc})
            for libs in ([ssl], [ssl, original], [ssl, libc, original], [libc], [ssl, libc, twin],
                         [libc, prefix + "openssl-3.5.9"], [ssl, libc, prefix + "libssh2-1.11.1"],
                         [ssl, libc, prefix + "krb5-1.22.3-lib"]):
                run.return_value.stdout = "\n".join([root, APP, *libs])
                with self.subTest(libs=libs), self.assertRaises(ValueError):
                    audit["runtime_paths"](root, APP, libc)

    def test_rejects_privileged_or_unreadable_executables(self):
        for mode in (0o4755, 0o2755, 0o111):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as tar:
                for path, data in PAYLOADS.items():
                    info = tarfile.TarInfo(path)
                    info.size = len(data)
                    info.mode = mode
                    tar.addfile(info, io.BytesIO(data))
            with self.assertRaisesRegex(ValueError, "invalid Windmill image executable"):
                self.verify(image([buffer.getvalue(), self.custom]))

    def test_wrong_tag_revision_cmd_and_unexpected_entrypoint(self):
        self.invalid(image([self.layer, self.custom], alter_manifest=lambda m: m.update(RepoTags=["windmill:wrong"])))
        self.invalid(image([self.layer, self.custom], alter_config=lambda c: c["config"]["Labels"].update({LABEL + "revision": "a" * 40})))
        self.invalid(image([self.layer, self.custom], alter_config=lambda c: c["config"].update(Cmd=["/bin/sh"])))
        self.invalid(image([self.layer, self.custom], alter_config=lambda c: c["config"].update(Entrypoint=["/bin/sh"])))

    def test_rejects_outer_layer_and_config_digest_tampering(self):
        for i in (0, 2):
            def tamper(outer):
                name, kind, content = outer[i]
                outer[i] = (name, kind, content[:-1] + b"x")
            self.invalid(image([self.layer, self.custom], alter_outer=tamper))

    def test_layer_order_and_config_diff_ids_are_required(self):
        self.invalid(image([self.layer, self.custom], alter_manifest=lambda m: m["Layers"].reverse()))
        self.invalid(image([self.layer, self.custom], alter_config=lambda c: c["rootfs"]["diff_ids"].reverse()))

    def test_rejects_whiteout_opaque_overlay_overwrite_and_ancestor_hiding(self):
        for entry in [
            regular(APP + "/bin/.wh..windmill-wrapped", b""),
            regular("./nix/.wh..wh..opq", b""),
            regular(ELF, PAYLOADS[ELF]),
            (APP + "/bin", tarfile.SYMTYPE, "/somewhere"),
            (WRAPPER + "/child", tarfile.REGTYPE, b"x"),
            ("/nix/store/hardlink", tarfile.LNKTYPE, WRAPPER),
        ]:
            self.invalid(image([self.layer, self.custom, archive([entry])]))

    def test_rejects_symlink_ancestor_in_same_layer_and_bad_elf(self):
        alias = "/nix/store/alias"
        self.invalid(image([self.layer, self.custom, archive([(alias, tarfile.SYMTYPE, APP), regular(alias + "/entry", b"x")])]))
        replaced = archive(self.store + [directory(APP), directory(APP + "/bin"),
                                        regular(ELF, b"wrong"), regular(WRAPPER, PAYLOADS[WRAPPER])])
        self.invalid(image([replaced, self.custom]))

    def test_pax_and_gnu_extended_names_and_link_targets(self):
        long = "a" * 120
        target = APP + "/lib/" + long
        for format in (tarfile.PAX_FORMAT, tarfile.GNU_FORMAT):
            other = archive(self.store + [("/nix/store/" + long, tarfile.SYMTYPE, target)], format=format)
            self.verify(image([self.layer, other, self.custom]))

    def test_rejects_truncated_extra_and_incomplete_archives(self):
        content = image([self.layer, self.custom])
        self.invalid(content[:-1])
        self.invalid(content + b"hidden")
        self.invalid(image([self.custom]))
        self.invalid(image([self.layer, self.custom], alter_outer=lambda members: members.append(members[-1])))

    def test_rejects_noncanonical_traversal_and_sparse_metadata(self):
        self.invalid(image([self.layer, self.custom, archive([regular(APP + "/bin/../hidden", b"x")])]))
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo("other")
            info.pax_headers = {"SCHILY.xattr.trusted.overlay.opaque": "y"}
            tar.addfile(info)
        self.invalid(image([self.layer, self.custom, buffer.getvalue()]))


if __name__ == "__main__":
    unittest.main()
