"""Local paired readback tests with two actual disposable encrypted Restic repositories."""

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_pair_readback as bridge


NOW = 1797674400
RUN = "f3" * 16


def digest_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("restic"), "run in the Womb development shell with Restic")
class PairReadbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.origins = Path(temp.name).resolve()
        cls.expected = {}
        for role in bridge.lease.ROLES:
            base = cls.origins / role
            base.mkdir(mode=0o700)
            repo = base / "repository"
            escrow = base / "escrow"
            escrow.write_text(f"synthetic-only-{role}-password\n")
            escrow.chmod(0o600)
            payload = base / "fixture"
            payload.write_text(f"synthetic-only {role}\n")

            def restic(*args):
                result = subprocess.run(["restic", "--no-cache", "--repo", str(repo), "--password-file", str(escrow),
                                         *args], cwd=base, env={"PATH": os.environ["PATH"], "HOME": str(base)},
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                        check=False, timeout=20)
                if result.returncode:
                    raise RuntimeError("fixture Restic setup failed")
                return result.stdout

            restic("init")
            restic("backup", "--host", role, "--tag", "terrace", str(payload))
            snapshot, = json.loads(restic("snapshots", "--json"))
            cls.expected[role] = {"schema": 1, "host": role, "tag": "terrace", "snapshotId": snapshot["id"],
                                  "configSha256": digest_file(repo / "config"), "escrowSha256": digest_file(escrow),
                                  "files": {str(payload): digest_file(payload)}}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.run = self.root / RUN
        self.run.mkdir(mode=0o700)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir(mode=0o700)
        self.now = NOW
        digest = bridge.pair.digest
        self.plan = bridge.pair.Plan(RUN, digest("creator"), digest("inputs"), digest("baseline"), digest("adapter"),
                                     digest("source"), digest("storage"), digest("reader"), NOW + 18000)
        bridge.lease.write_private(self.run / bridge.pair.STARTED, {"run": RUN,
                                                                   "approvedSha256": self.plan.approval_sha256()})
        self.snapshots = tuple(bridge.pair.Snapshot(
            bridge.pair.Host("original", role, 10 + index, 20 + index), self.plan.storage_scope,
            manifest["snapshotId"], manifest["configSha256"], manifest["escrowSha256"],
            digest([role, "state"]), NOW - 15, NOW - 1)
            for index, (role, manifest) in enumerate(self.expected.items()))
        self.exports = {}
        self.adapter = bridge.PairReadback(reader_scope=self.plan.reader_scope, storage_scope=self.plan.storage_scope,
                                           source_scope=self.plan.builder_scope, scratch=self.scratch,
                                           receive=lambda call, _snapshots: self.exports[call.step], now=lambda: self.now)

    def stage(self, step):
        staged = []
        for snapshot in self.snapshots:
            role = snapshot.host.role
            root = self.root / (step + "-" + role)
            root.mkdir(mode=0o700)
            repo = root / "repository"
            escrow, manifest = root / "escrow", root / "manifest.json"
            shutil.copytree(self.origins / role / "repository", repo)
            shutil.copy2(self.origins / role / "escrow", escrow)
            bridge.lease.write_private(manifest, self.expected[role])
            staged.append(bridge.RoleExport(RUN, step, self.plan.reader_scope, self.plan.builder_scope,
                                            bridge.pair.digest([step, role]), self.now, snapshot, repo, escrow,
                                            manifest, digest_file(manifest)))
        self.exports[step] = tuple(staged)

    def call(self, step, *, interrupted=lambda: False, seconds=60, monotonic=time.monotonic):
        return bridge.pair.Call(self.plan, self.run, step, seconds, interrupted, monotonic() + seconds, monotonic)

    def read(self, step, **kwargs):
        return self.adapter.readback(self.call(step, **kwargs), self.snapshots)

    def test_two_real_reads_per_checkpoint_and_no_restored_files_remain(self):
        with patch.object(bridge.reader, "readback", wraps=bridge.reader.readback) as verify:
            for step in bridge.STEPS:
                self.stage(step)
                result = self.read(step)
                self.assertEqual(result, bridge.pair.Readback(self.plan.reader_scope, self.snapshots, True))
                self.assertEqual(list(self.scratch.iterdir()), [])
                self.assertTrue((self.run / bridge._record(step, "verified")).is_file())
            self.assertEqual(verify.call_count, 4)
            for first, second in ((0, 1), (2, 3)):
                self.assertGreater(verify.call_args_list[first].kwargs["timeout"],
                                   verify.call_args_list[second].kwargs["timeout"])

    def test_replay_and_export_reuse_block_the_later_checkpoint(self):
        early, late = bridge.STEPS
        self.stage(early)
        self.read(early)
        with self.assertRaisesRegex(bridge.pair.Refused, "already attempted"):
            self.read(early)
        self.exports[late] = tuple(replace(entry, step=late, export_id=bridge.pair.digest([late, entry.export_id]))
                                   for entry in self.exports[early])
        with self.assertRaisesRegex(bridge.pair.Refused, "share an artifact"):
            self.read(late)
        self.assertFalse((self.run / bridge._record(late, "verified")).exists())

    def test_late_read_rejects_a_newly_authenticated_but_different_file_map(self):
        early, late = bridge.STEPS
        self.stage(early)
        self.read(early)
        self.stage(late)
        app, relay = self.exports[late]
        changed = dict(self.expected["app"], files={"/different": "a" * 64})
        app.manifest.write_text(json.dumps(changed))
        self.exports[late] = replace(app, manifest_sha256=digest_file(app.manifest)), relay
        with patch.object(bridge.reader, "readback") as verify:
            with self.assertRaisesRegex(bridge.pair.Refused, "file manifest changed"):
                self.read(late)
            verify.assert_not_called()
        self.assertFalse((self.run / bridge._record(late, "verified")).exists())

    def test_late_read_requires_successful_earlier_checkpoint(self):
        self.stage(bridge.STEPS[1])
        with self.assertRaises(bridge.pair.Refused):
            self.read(bridge.STEPS[1])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def test_scope_stale_pair_order_detached_manifest_and_snapshot_are_rejected(self):
        step = bridge.STEPS[0]
        self.stage(step)
        app, relay = self.exports[step]
        invalid = (
            (replace(app, source_scope=self.plan.storage_scope), relay),
            (replace(app, reader_scope=self.plan.storage_scope), relay),
            (replace(app, step=bridge.STEPS[1]), relay),
            (replace(app, observed_at=NOW - 99), relay),
            (replace(app, snapshot=replace(app.snapshot, storage_scope=self.plan.reader_scope)), relay),
            (replace(app, snapshot=replace(app.snapshot, snapshot_id="9" * 64)), relay),
            (replace(app, manifest_sha256="a" * 64), relay),
            (relay, app),
        )
        with patch.object(bridge.reader, "readback") as verify:
            for entries in invalid:
                with self.subTest(entries=entries):
                    self.exports[step] = entries
                    with self.assertRaises(bridge.pair.Refused):
                        self.read(step)
            verify.assert_not_called()

    def test_manifest_claim_escrow_or_repository_drift_never_publishes_success(self):
        early, late = bridge.STEPS
        self.stage(early)
        app, relay = self.exports[early]
        claimed = {**self.expected["app"], "configSha256": "a" * 64}
        app.manifest.write_text(json.dumps(claimed))
        self.exports[early] = replace(app, manifest_sha256=digest_file(app.manifest)), relay
        with self.assertRaisesRegex(bridge.pair.Refused, "manifest does not match"):
            self.read(early)
        app.manifest.write_text(json.dumps(self.expected["app"]))
        self.exports[early] = replace(app, manifest_sha256=digest_file(app.manifest)), relay
        escrow = app.escrow.read_bytes()
        app.escrow.write_text("wrong synthetic password")
        with self.assertRaisesRegex(bridge.pair.Refused, "escrow differs"):
            self.read(early)
        app.escrow.write_bytes(escrow)
        self.read(early)
        self.stage(late)
        config = self.exports[late][1].repository / "config"
        config.chmod(0o600)
        config.write_bytes(config.read_bytes() + b"\n")
        with self.assertRaises(bridge.pair.Refused):
            self.read(late)
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertFalse((self.run / bridge._record(late, "verified")).exists())

    def test_interruption_after_one_real_restore_cleans_both_roles_and_refuses_replay(self):
        step = bridge.STEPS[0]
        self.stage(step)
        real = bridge.reader.readback
        stopped = False

        def observe(*args, **kwargs):
            nonlocal stopped
            result = real(*args, **kwargs)
            stopped = True
            return result

        with patch.object(bridge.reader, "readback", side_effect=observe) as verify:
            with self.assertRaises(InterruptedError):
                self.read(step, interrupted=lambda: stopped)
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertFalse((self.run / bridge._record(step, "verified")).exists())
        with self.assertRaisesRegex(bridge.pair.Refused, "already attempted"):
            self.read(step)

    def test_second_role_does_not_reset_the_shared_deadline(self):
        step = bridge.STEPS[0]
        self.stage(step)
        real = bridge.reader.readback
        clock = [10.0]

        def consume(*args, **kwargs):
            result = real(*args, **kwargs)
            clock[0] += 58
            return result

        with patch.object(bridge.reader, "readback", side_effect=consume) as verify:
            with self.assertRaisesRegex(bridge.pair.Refused, "insufficient time"):
                self.read(step, monotonic=lambda: clock[0])
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(list(self.scratch.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
