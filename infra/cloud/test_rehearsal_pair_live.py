"""Offline tests of the Linux side of the independently approved rehearsal session."""

from base64 import b64encode
from contextlib import nullcontext
from dataclasses import asdict
import hashlib
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_live as live
from rehearsal_pair_session import Composition
from rehearsal_pair_storage_lease import StorageEndpoint
from rehearsal_production_transition import ED25519_WIRE_PREFIX
import rehearsal_production_pair as pair
from test_rehearsal_production_pair import START


PAIR = "a" * 32
STORAGE = "b" * 32
ARMOR = "-----BEGIN SSH SIGNATURE-----\nQUJD\n-----END SSH SIGNATURE-----\n"


def key(byte):
    return b"ssh-ed25519 " + b64encode(ED25519_WIRE_PREFIX + byte * 32)


class FakeWriter:
    def __init__(self, path, checksum, _runner):
        raw = lease.read_private(path, 65536)
        assert hashlib.sha256(raw).hexdigest() == checksum
        self.config_path = path
        self.plan = pair.Plan(**lease.parse_json(raw)["plan"])


class Fixture:
    def __init__(self, root):
        self.root = root
        self.pair_directory = root / PAIR
        self.storage_directory = root / STORAGE
        self.settings = root / "storage-settings"
        self.material = root / "material"
        self.tools = root / "tools"
        for directory in (self.pair_directory, self.storage_directory, self.settings, self.material, self.tools):
            directory.mkdir(mode=0o700)
        (self.pair_directory / "pair-stage-tools").symlink_to(self.tools, target_is_directory=True)
        self.ready = SimpleNamespace(pair_directory=self.pair_directory, storage_directory=self.storage_directory,
                                     stage_spec=self.material / "stage-spec.json", stage_spec_sha256=pair.digest("stage"),
                                     prewarm_host_key_sha256=pair.digest("fixture"), run_ca=self.material / "ca",
                                     run_ca_sha256=pair.digest("CA"), storage_nonce_sha256=pair.digest("nonce"),
                                     storage_bootstrap_public=self.storage_directory / "operator-ed25519.pub",
                                     role_inputs={})
        live.rescue.write_new_text(self.ready.storage_bootstrap_public, key(b"S").decode() + "\n")
        self.spec = {"source": root / "source", "source_sha256": pair.digest("source"), "storage_run": STORAGE}
        self.pair_plan = pair.Plan(PAIR, pair.digest("creator"), pair.digest("inputs"), pair.digest("baseline"),
                                   self.spec["source_sha256"], pair.digest("builder"), pair.digest("storage"),
                                   pair.digest("reader"), START + 21500)
        plan = SimpleNamespace(run=STORAGE, pair_run=PAIR, pair_expires_at=self.pair_plan.expires_at,
                               adapter_sha256=self.spec["source_sha256"], creator_sha256=self.pair_plan.creator_sha256,
                               nonce_sha256=self.ready.storage_nonce_sha256, operator_public_key=key(b"S").decode())
        tools = {name: str(self.tools / "bin" / name) for name in ("restic", "pulumi", "tailscale", "tailscaled")}
        path = str(self.tools / "bin") + ":" + str(live.stage.SYSTEM_PATH) + ":/run/wrappers/bin"
        self.storage = SimpleNamespace(plan=plan, directory=self.storage_directory, path=self.settings / "config.json",
                                       cfg=SimpleNamespace(source=self.spec["source"], child_path=path),
                                       pulumi=tools["pulumi"], credential_sha256=pair.digest("credential"))
        self.prewarm = {"schema": 1, "mode": "prewarm", "launchable": False, "run": PAIR, "storageRun": STORAGE,
                        "inputsSha256": self.ready.stage_spec_sha256, "hostKeySha256": self.ready.prewarm_host_key_sha256,
                        "sourceSha256": self.spec["source_sha256"], "creatorSha256": self.pair_plan.creator_sha256,
                        "tools": tools, "toolRoot": str(self.tools)}
        lease.write_private(self.pair_directory / live.stage.PREWARM, self.prewarm)

        pin = self.storage_directory / "original-relay-bootstrap-known-hosts"
        self.pin = "8.8.8.8 " + key(b"P").decode() + "\n"
        live.rescue.write_new_text(pin, self.pin)
        self.endpoint = StorageEndpoint(STORAGE, "8.8.8.8", 7, 8, "hel1",
                                        self.storage_directory / "operator-ed25519", pin, START + 21600)
        self.context = Composition(self.endpoint,
                                   SimpleNamespace(host_key_sha256=hashlib.sha256(self.pin.encode()).hexdigest()),
                                   {}, self.pair_plan.baseline_sha256, self.pair_plan.storage_scope,
                                   time.monotonic() + 250, lambda: False)
        self.digests = {role: pair.digest(role) for role in lease.ROLES}
        self.events = []
        self.bad_reply = None
        self.materialized = None

    def construct(self):
        with (patch.object(live, "load_prepared_inputs", return_value=self.ready),
              patch.object(live.stage, "spec_document", return_value=self.spec),
              patch.object(live.stage, "resolved_tools", return_value=self.prewarm["tools"]),
              patch.object(live, "StorageLease", return_value=self.storage),
              patch.object(live.apply, "source_sha", return_value=self.pair_plan.creator_sha256)):
            enrolled = live.Live(self.root, pair.digest("receipt"), self.storage.path, pair.digest("storage config"), None,
                                 {role: key(bytes([i])) for i, role in enumerate(lease.ROLES, start=1)}, self.exchange)
        enrolled.operator = SimpleNamespace(session=SimpleNamespace(_interrupted=lambda: False))
        return enrolled

    def stage(self, mode, directory, path, digest, pin, pin_sha, _runner, *, timeout, interrupted):
        assert mode == "materialize" and directory == self.pair_directory
        assert path == self.ready.stage_spec and digest == self.ready.stage_spec_sha256
        assert lease.read_private(pin, 4096) == key(b"P") + b"\n"
        assert pin_sha == live.sha_private(pin) and 60 <= timeout <= live.MAX_MATERIALIZE and not interrupted()
        self.materialized = {**self.prewarm, "mode": mode, "launchable": True, "hostKeySha256": pin_sha,
                             "config": {"from": "stage"}, "targets": {"from": "stage"},
                             "productionInputsSha256": self.pair_plan.production_inputs_sha256,
                             "secretsStageSha256": pair.digest("sealed")}
        lease.write_private(directory / live.stage.MATERIALIZED, self.materialized)
        return self.materialized

    def exchange(self, event, body, deadline, interrupted):
        assert deadline > time.monotonic() and not interrupted()
        self.events.append((event, body))
        if event == "prepare-pair":
            assert body == {"materialized": self.materialized, "host": self.endpoint.host, "pin": self.pin,
                            "server_id": self.endpoint.server_id, "ip_id": self.endpoint.ip_id,
                            "digests": self.digests, "storage_scope": self.pair_plan.storage_scope,
                            "baseline_sha256": self.pair_plan.baseline_sha256}
            doc = {"schema": 1, "plan": asdict(self.pair_plan), "config": self.materialized["config"],
                   "targets": self.materialized["targets"], "approval_public_key": key(b"A").decode(),
                   "pulumi_binary": self.prewarm["tools"]["pulumi"], "credential_sha256": self.storage.credential_sha256,
                   "approved_sha256": self.pair_plan.approval_sha256()}
            if self.bad_reply == event:
                doc["targets"] = {"unreviewed": 1}
            return doc
        if event == "inspect":
            assert body == {"digests": self.digests}
            return {"verified": self.bad_reply != event}
        if event.startswith(("storage-", "pair-")):
            system, phase = event.split("-", 1)
            assert body["phase"] == phase
            return {"phase": phase, "run": "f" * 32 if self.bad_reply == event else (STORAGE if system == "storage" else PAIR),
                    "sha256": hashlib.sha256(body["review"].encode()).hexdigest(), "signature": ARMOR}
        assert event in ("check-before-retire", "check-before-restore")
        return {"verified-step": event}

    def preview(self, directory, phase):
        stage = directory / phase
        stage.mkdir(mode=0o700)
        lease.write_private(stage / "review.json", {"phase": phase})
        lease.write_private(stage / "plan.json", {"synthetic": True})
        lease.write_private(directory / f"{phase}-input.json", {"phase": phase})
        return live.sha_private(stage / "review.json")

    def call(self, step):
        return pair.Call(self.pair_plan, self.pair_directory, step, pair.BOUNDS[step], lambda: False,
                         time.monotonic() + pair.BOUNDS[step], time.monotonic)


class LiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.fixture = Fixture(Path(scratch.name).resolve())

    def prepare(self, adapter):
        with (patch.object(live.stage, "stage", side_effect=self.fixture.stage),
              patch.object(live, "PairWriter", FakeWriter), patch.object(live.time, "time", return_value=START)):
            return adapter._prepare_pair(self.fixture.context, self.fixture.digests)

    def test_prepares_exact_writer_and_places_both_scoped_signatures(self):
        fixture = self.fixture
        adapter = fixture.construct()
        preview = fixture.preview(fixture.storage_directory, "foundation")
        adapter._storage_review("foundation", preview, time.monotonic() + 20)
        self.assertEqual(lease.read_private(fixture.settings / "foundation-approval.sig", 4096).decode(), ARMOR)
        prepared = self.prepare(adapter)
        self.assertEqual(prepared.writer.plan, fixture.pair_plan)
        self.assertEqual(prepared.relay_ca, fixture.ready.run_ca)
        self.assertEqual(prepared.host_stage_sha256, fixture.materialized["secretsStageSha256"])
        preview = fixture.preview(fixture.pair_directory, "replacement")
        self.assertTrue(adapter._pair_review(fixture.call("create-replacement"), "replacement", preview))
        self.assertEqual(lease.read_private(adapter.pair_settings / "replacement-approval.sig", 4096).decode(), ARMOR)
        self.assertTrue(adapter._inspect_reader(fixture.call("preflight"), fixture.context, fixture.digests))
        self.assertEqual([event for event, _ in fixture.events],
                         ["storage-foundation", "prepare-pair", "pair-replacement", "inspect"])

    def test_wrong_signature_run_and_writer_target_are_refused_before_installing_them(self):
        fixture = self.fixture
        adapter = fixture.construct()
        preview = fixture.preview(fixture.storage_directory, "foundation")
        fixture.bad_reply = "storage-foundation"
        with self.assertRaisesRegex(pair.Refused, "signature scope"):
            adapter._storage_review("foundation", preview, time.monotonic() + 20)
        self.assertFalse((fixture.settings / "foundation-approval.sig").exists())
        fixture.bad_reply = "prepare-pair"
        with self.assertRaisesRegex(pair.Refused, "writer configuration differs"):
            self.prepare(adapter)
        self.assertFalse(adapter.pair_settings.exists())

    def test_independent_readback_uses_exact_roles_and_shared_deadlines(self):
        fixture = self.fixture
        adapter = fixture.construct()
        self.prepare(adapter)
        snapshots = tuple(SimpleNamespace(host=pair.Host("original", role, i, i + 10))
                          for i, role in enumerate(lease.ROLES, start=1))
        paths = []
        for role in lease.ROLES:
            path = fixture.pair_directory / (role + ".manifest")
            live.rescue.write_new_text(path, role + "\n")
            paths.append(path)
        for step in ("check-before-retire", "check-before-restore"):
            call = fixture.call(step)
            request = {"resolves": step}
            with (patch.object(live.witness, "make_request", return_value=request) as make,
                  patch.object(live.witness, "verify_response",
                               return_value=pair.Readback(fixture.pair_plan.reader_scope, snapshots, True)) as verify):
                result = adapter._readback(call, snapshots, tuple(paths))
                self.assertTrue(result.full_read_and_reconciled)
                make.assert_called_once_with(call, snapshots, {"app": b"app\n", "relay": b"relay\n"})
                verify.assert_called_once_with(call, snapshots, request, {"verified-step": step})

    def test_run_hands_prepared_role_material_to_linux_operator(self):
        fixture = self.fixture
        for index, role in enumerate(lease.ROLES, start=1):
            public = fixture.material / (role + ".pub")
            live.rescue.write_new_text(public, key(bytes([index + 10])).decode() + "\n")
            fixture.ready.role_inputs[role] = SimpleNamespace(writer_identity=fixture.material / role,
                                                              writer_public=public, password_file=fixture.root / (role + ".password"))
        adapter = fixture.construct()
        with (patch.object(live.sys, "platform", "linux"),
              patch.object(live, "reviewed_runtime", return_value=nullcontext()) as runtime,
              patch.object(live, "PairOperator", return_value=SimpleNamespace(run=lambda: {"status": "synthetic"})) as run):
            self.assertEqual(adapter.run(), {"status": "synthetic"})
        runtime.assert_called_once_with(fixture.storage.cfg.child_path)
        self.assertEqual(run.call_args.args, (fixture.storage,))
        settings = run.call_args.kwargs
        self.assertEqual(settings["restic"], fixture.prewarm["tools"]["restic"])
        self.assertEqual(tuple(row.role for row in settings["roles"]), lease.ROLES)
        self.assertEqual(tuple(row.reader_public_key for row in settings["roles"]), tuple(adapter.reader_keys.values()))
        self.assertEqual(settings["readback"], adapter._readback)

    def test_expired_exchange_never_sends_and_prewarm_drift_is_refused(self):
        fixture = self.fixture
        adapter = fixture.construct()
        with self.assertRaisesRegex(pair.Refused, "deadline reached"):
            adapter._exchange("inspect", {}, time.monotonic() - 1, lambda: False)
        self.assertEqual(fixture.events, [])
        receipt = fixture.pair_directory / live.stage.PREWARM
        receipt.unlink()
        lease.write_private(receipt, {**fixture.prewarm, "launchable": True})
        with self.assertRaisesRegex(pair.Refused, "prewarm"):
            fixture.construct()


if __name__ == "__main__":
    unittest.main()
