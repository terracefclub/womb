"""Offline staging tests with a synthetic Nix store and launch runner."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import rehearsal_pair_stage as stage
from rehearsal_lease_driver import Outcome
from test_rehearsal_pair_hold import RUN, pair


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def synthetic_public(value):
    encoded = base64.b64encode(stage.rescue.KEY_PREFIX + bytes([value]) * 32).decode("ascii")
    return f"ssh-ed25519 {encoded}\n".encode()


class FakeNix:
    def __init__(self, fixture):
        self.fixture = fixture
        self.builds = []
        self.bad_link = False
        self.room = 0

    def run(self, argv, timeout, *, label, cwd, env, grace, interrupted):
        assert timeout > 0 and not interrupted()
        if argv[1:3] == ["-y", "-f"]:
            return Outcome(0, synthetic_public(1 if Path(argv[3]).name == "operator-ed25519" else 2))
        if argv[1:4] == ["-q", "-t", "ed25519"]:
            key = Path(argv[-1])
            self.fixture.private_file(key, b"synthetic fixture")
            self.fixture.private_file(key.with_suffix(".pub"), synthetic_public(2))
            return Outcome(0, b"")
        if label == "builder room":
            assert argv[0].endswith("/platform/heavy-room") and argv[1:4] == ["--once", "8", "daemon"]
            return SimpleNamespace(code=self.room, reason=None)
        assert argv[1:5] == ["-I", "-B", "-c", stage.QUIET_EXEC]
        argv = argv[5:]
        assert argv[0] == str(self.fixture.nix)
        assert argv[1:10] == ["--extra-experimental-features", "nix-command flakes", "--option", "builders", "",
                              "build", "--impure", "--json", "--out-link"]
        link = Path(argv[10])
        expression = argv[12]
        self.builds.append((link, expression))
        key = f"{len(self.builds):032x}"
        if link.name == "pair-stage-tools":
            output = self.fixture.store / (key + "-terrace-pair-controller-tools")
            binaries = output / "bin"
            binaries.mkdir(parents=True)
            for name in stage.TOOLS.values():
                (binaries / name).touch(mode=0o700)
        else:
            role = link.name.rsplit("-", 1)[-1]
            output = self.fixture.store / (key + f"-terrace-lease-{role}-install.json")
            system = self.fixture.store / (key + f"-nixos-system-{role}-reviewed")
            disko = self.fixture.store / (key + "-disko")
            installer = self.fixture.store / (key + "-nixos-install")
            system.mkdir()
            disko.touch()
            installer.touch()
            output.write_text(json.dumps({"schema": 1, "role": role, "device": "/dev/sda",
                                          "system": str(system), "disko": str(disko), "installer": str(installer)}))
        link.symlink_to(self.fixture.store if self.bad_link else output)
        return Outcome(0, json.dumps([{"outputs": {"out": str(output)}}]).encode())


class StageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.directory = self.root / RUN
        self.store = self.root / "store"
        self.source = self.root / "source"
        self.scratch = self.root / "scratch"
        self.tfc = self.root / "tfc-source"
        for path in (self.directory, self.store, self.source, self.scratch, self.tfc):
            path.mkdir(mode=0o700)
        (self.source / "infra/cloud").mkdir(parents=True)
        (self.source / "platform").mkdir()
        (self.source / "infra/cloud/rehearsal_lease.py").write_text("# synthetic reviewed expiry script\n")
        self.spec_path = self.root / "stage-inputs.json"
        self.fixture_pin = self.root / "fixture-ssh-public"
        self.live_pin = self.root / "live-ssh-public"
        self.private_file(self.fixture_pin, synthetic_public(5))
        self.private_file(self.live_pin, synthetic_public(6))
        self.private_file(self.directory / "operator-ed25519", b"fixture")
        self.private_file(self.directory / "operator-ed25519.pub", synthetic_public(1))
        self.ca = self.root / "ca.pem"
        self.ca.write_text("-----BEGIN CERTIFICATE-----\nfixture\n-----END CERTIFICATE-----\n")
        self.kexec = self.root / "archive"
        self.kexec.write_text("installer archive fixture")
        self.nix = self.root / "approved-nix"
        self.nix.touch(mode=0o700)
        self.web, self.cms = self.root / "web.tar.gz", self.root / "cms.tar.gz"
        for file in (self.web, self.cms):
            file.write_text(file.name)
        pair.lease.write_private(self.source / "platform/website-release.json", {
            "web": sha(self.web), "cms": sha(self.cms), "revision": "c" * 40,
        })
        inputs = self.root / "secrets.json"
        pair.lease.write_private(inputs, {})
        self.spec = {"schema": 1, "source": str(self.source), "source_sha256": stage.driver.tree_manifest(self.source),
                     "revision": "a" * 40, "storage_run": "b" * 32, "scratch": str(self.scratch), "secrets_inputs": str(inputs),
                     "secrets_inputs_sha256": sha(inputs), "credential_file": str(self.root / "external-credential-ref"),
                     "run_ca": str(self.ca), "run_ca_sha256": sha(self.ca), "web_archive": str(self.web),
                     "cms_archive": str(self.cms), "tfc_source": str(self.tfc), "kexec_archive": str(self.kexec),
                     "kexec_sha256": sha(self.kexec), "deploy_keys": ["reviewed:" + "a" * 43 + "=",
                                                                   "spare:" + "b" * 43 + "="],
                     "app_disk_gb": 320, "relay_disk_gb": 40, "nix": str(self.nix), "sudo": "/run/wrappers/bin/sudo"}
        pair.lease.write_private(self.spec_path, self.spec)
        self.runner = FakeNix(self)
        self.stages = {}
        for offset, key in enumerate(stage.PHASE_HOSTS, 10):
            phase, role = key
            root = self.scratch / f"{phase}-{role}"
            root.mkdir(mode=0o700)
            content = root / "ssh_host_ed25519_key.pub"
            self.private_file(content, synthetic_public(offset))
            self.stages[key] = SimpleNamespace(stage=root, public=content)

        real_is_file = Path.is_file
        real_access = os.access
        sudo = Path("/run/wrappers/bin/sudo")
        def check_file(path):
            return path == sudo or real_is_file(path)

        def check_access(path, mode):
            return path == sudo or real_access(path, mode)

        patches = (
            patch.object(stage, "STORE", self.store),
            patch.object(stage.rescue, "STORE", re.compile(re.escape(str(self.store)) + r"/[0-9a-f]{32}-[^/]+")),
            patch.object(Path, "is_file", check_file),
            patch.object(os, "access", check_access),
            patch.object(stage.driver, "stage_project", side_effect=self.creator),
            patch.object(stage.apply, "source_sha", side_effect=lambda *_args: "e" * 64),
            patch.object(stage, "prepare_secrets", side_effect=self.secrets),
            patch.object(stage.PairHostSecrets, "stages", return_value=self.stages),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def private_file(path, data):
        stage.lease_install_plan.write_new_bytes(path, data)

    def creator(self, directory, source, bun, runner):
        self.assertEqual((directory, source), (self.directory, self.source))
        self.assertTrue(bun.endswith("/bin/bun"))
        return "e" * 64

    def secrets(self, directory, scratch, tool, spec_path, spec_sha, runner, *, interrupted, tool_path):
        self.assertEqual((directory, scratch), (self.directory, self.scratch))
        self.assertTrue(tool.endswith("/bin/terrace-secrets"))
        self.assertIn("/bin", tool_path)
        pair.lease.write_private(directory / "production-pair-secrets.json", {"escrowRecipient": "age1" + "q" * 58})
        return "f" * 64

    def invoke(self, mode, pin=None, *, interrupted=lambda: False):
        pin = pin or (self.fixture_pin if mode == "prewarm" else self.live_pin)
        return stage.stage(mode, self.directory, self.spec_path, sha(self.spec_path), pin, sha(pin), self.runner,
                           timeout=120, interrupted=interrupted)

    def test_multicall_tailscale_keeps_cli_argv_zero_and_rejects_external_link(self):
        root = self.store / "profile"
        binaries = root / "bin"
        binaries.mkdir(parents=True)
        for name in stage.TOOLS.values():
            (binaries / name).touch(mode=0o700)
        cli = binaries / "tailscale"
        cli.unlink()
        cli.symlink_to("tailscaled")
        tools = stage.resolved_tools(root)
        self.assertEqual(tools["tailscale"], str(cli))
        self.assertEqual(tools["tailscaled"], str(cli.resolve()))
        cli.unlink()
        cli.symlink_to(Path("/bin/sh"))
        with self.assertRaises(pair.Refused):
            stage.resolved_tools(root)

    def test_prewarm_realizes_fixture_and_materialize_rebuilds_only_roles_with_live_pin(self):
        warm = self.invoke("prewarm")
        self.assertFalse(warm["launchable"])
        self.assertNotIn("config", warm)
        self.assertEqual(len(self.runner.builds), 3)
        live = self.invoke("materialize")
        self.assertTrue(live["launchable"])
        self.assertEqual(len(self.runner.builds), 5)
        self.assertTrue(pair.is_digest(live["productionInputsSha256"]))
        self.assertEqual(live["toolRoot"], warm["toolRoot"])
        self.assertEqual(live["secretsStageSha256"], warm["secretsStageSha256"])
        self.assertNotEqual(live["stockOperatorFingerprint"], live["installedOperatorFingerprint"])
        self.assertFalse(Path(live["config"]["credential_file"]).exists())
        for role in pair.lease.ROLES:
            prewarm = pair.private_json(self.directory, f"production-pair-stage-prewarm-{role}-inputs.json")
            materialized = pair.private_json(self.directory, f"production-pair-stage-materialize-{role}-inputs.json")
            self.assertEqual(materialized, {**prewarm, "backupHostKey": self.live_pin.read_text().strip()})
            self.assertEqual(materialized["pairStorageRun"], self.spec["storage_run"])
            self.assertEqual(materialized["operatorKeys"], [synthetic_public(2).decode().strip()])
            self.assertEqual(materialized["backupPort"], 22433)
            self.assertEqual(live["targets"][f"original-{role}"]["outputs"], live["targets"][f"replacement-{role}"]["outputs"])
            self.assertNotEqual(live["targets"][f"original-{role}"]["host_public"], live["targets"][f"replacement-{role}"]["host_public"])

    def test_prewarmer_cannot_emit_live_config_and_cannot_reuse_fixture_pin(self):
        self.invoke("prewarm")
        with self.assertRaises(pair.Refused):
            self.invoke("materialize", self.fixture_pin)
        self.assertFalse((self.directory / stage.MATERIALIZED).exists())
        self.assertEqual(len(self.runner.builds), 3)

    def test_modified_reviewed_release_and_source_refused_before_any_build(self):
        self.web.write_text("changed website release")
        with self.assertRaises(pair.Refused):
            self.invoke("prewarm")
        self.web.write_text(self.web.name)
        (self.source / "unexpected").touch()
        with self.assertRaises(pair.Refused):
            self.invoke("prewarm")
        self.assertFalse(self.runner.builds)

    def test_wrong_output_root_and_cancelled_stage_fail_closed(self):
        with self.assertRaises(InterruptedError):
            self.invoke("prewarm", interrupted=lambda: True)
        self.assertFalse(self.runner.builds)
        self.runner.bad_link = True
        with self.assertRaises(pair.Refused):
            self.invoke("prewarm")
        self.assertFalse((self.directory / stage.PREWARM).exists())

    def test_without_room_on_the_builder_nothing_is_built(self):
        self.runner.room = 75
        with patch.object(stage.BoundedStage, "pause", staticmethod(lambda seconds: None)), \
                self.assertRaisesRegex(pair.Refused, "no room"):
            self.invoke("prewarm")
        self.assertFalse(self.runner.builds)

    def test_bad_input_digest_and_wrong_pin_refused_before_nix(self):
        with self.assertRaises(pair.Refused):
            stage.stage("prewarm", self.directory, self.spec_path, "0" * 64, self.fixture_pin, sha(self.fixture_pin),
                        self.runner)
        with self.assertRaises(pair.Refused):
            stage.stage("prewarm", self.directory, self.spec_path, sha(self.spec_path), self.fixture_pin, "0" * 64,
                        self.runner)
        self.assertFalse(self.runner.builds)

    @unittest.skipUnless(shutil.which("nix-instantiate"), "requires the Nix parser only")
    def test_tool_and_role_expressions_are_valid_nix(self):
        src = Path('/tmp/contains space "quotes" ${mustStayLiteral}')
        expressions = (stage.tool_expression(src), *(stage.role_expression(src, src / "inputs.json", role)
                                                     for role in pair.lease.ROLES))
        # The identity contract appends "/" and the relative file separately.
        # A Nix path normalizes away the first slash before the second addition.
        self.assertIn("tfcSource = inputs.tfcSource;", expressions[1])
        for expression in expressions:
            subprocess.run(["nix-instantiate", "--parse", "--expr", expression], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, check=True)
        out = subprocess.check_output(["nix-instantiate", "--eval", "--expr", 'builtins.typeOf (/. + "/tmp/example")'],
                                      stderr=subprocess.DEVNULL, timeout=5)
        self.assertEqual(out.strip(), b'"path"')


if __name__ == "__main__":
    unittest.main()
