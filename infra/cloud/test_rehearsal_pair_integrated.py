"""Run the locked provider fixture with real encrypted backups and both independent reads."""

from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_pair_reader as reader

from rehearsal_pair_readback import PairReadback, RoleExport, STEPS
from test_rehearsal_pair_restic import EncryptedPair
from test_rehearsal_production_pair import CLEAN, MAIN, file_hash, inventory, pair
from test_rehearsal_production_provider import FullAdapter


class IntegratedPair(FullAdapter, EncryptedPair):
    """Keep cloud operations in memory. Use actual Restic commands for every data operation."""

    def __init__(self, root, damaged_at=None):
        super().__init__(root)
        self.reader.chmod(0o700)
        self.damaged_at = damaged_at
        self.source_maps = {}
        self.exports = root / "staging"
        self.exports.mkdir(mode=0o700)
        self.checker = PairReadback(reader_scope=self.plan.reader_scope, storage_scope=self.plan.storage_scope,
                                    source_scope=self.plan.builder_scope, scratch=self.reader,
                                    receive=self.receive, now=lambda: self.at)

    def _op_backup(self, call, host, capture):
        self.source_maps[host.role] = {"/" + name: digest for name, digest in self.state(host).items()}
        return super()._op_backup(call, host, capture)

    def receive(self, call, snapshots):
        if call.step == STEPS[1] and any(self.disk(item.host).exists() for item in snapshots):
            raise RuntimeError("original disk survived retirement")
        records = []
        for item in snapshots:
            role = item.host.role
            base = self.exports / f"{call.step}-{role}"
            base.mkdir(mode=0o700)
            repo, escrow, manifest = base / "repo", base / "escrow", base / "manifest.json"
            shutil.copytree(self.bundle / "storage" / role, repo)
            shutil.copy2(self.bundle / "escrow" / role, escrow)
            pair.lease.write_private(manifest, {
                "schema": 1, "host": role, "tag": "terrace", "snapshotId": item.snapshot_id,
                "configSha256": item.repository_config_sha256, "escrowSha256": item.escrow_sha256,
                "files": self.source_maps[role],
            })
            if self.damaged_at == call.step and role == "relay":
                pack = next((repo / "data").glob("*/*"))
                pack.chmod(0o600)
                pack.write_bytes(b"damaged synthetic export")
            records.append(RoleExport(self.plan.run, call.step, self.plan.reader_scope, self.plan.builder_scope,
                                      pair.digest([call.step, role]), self.at, item, repo, escrow, manifest,
                                      file_hash(manifest)))
        return tuple(records)

    def _op_readback(self, call, snapshots):
        result = self.checker.readback(call, snapshots)
        self.reads.append(call.step)
        return result

    def _op_stop_local_writers(self, call):
        shutil.rmtree(self.exports)
        return super()._op_stop_local_writers(call)


@unittest.skipUnless(shutil.which("restic"), "requires the Womb shell with Restic")
class IntegratedRecoveryTest(unittest.TestCase):
    def exercise(self, fault=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture = IntegratedPair(Path(temp.name).resolve(), fault)
        result = fixture.execute()
        self.assertEqual(tuple(fixture.calls[-len(CLEAN):]), CLEAN)
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertFalse(fixture.armed)
        self.assertFalse(fixture.exports.exists())
        self.assertFalse(any(fixture.disks.iterdir()))
        self.assertFalse(any(fixture.reader.iterdir()))
        self.assertTrue(fixture.unrelated.is_file())
        self.assertTrue((fixture.directory / "closed.json").is_file())
        self.assertEqual(len(fixture.snapshots), 2, result)
        return fixture, result

    def test_from_reviewed_creation_through_fresh_restore_and_cleanup(self):
        fixture, result = self.exercise()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(tuple(fixture.calls), MAIN + CLEAN)
        self.assertEqual(tuple(fixture.reads), STEPS)
        self.assertTrue(result["recovery"]["syntheticStateMatched"])
        self.assertEqual(result["recovery"]["lastCoveredWriteAt"], fixture.last_writes)

    def test_corruption_stops_before_retirement_or_before_first_restore(self):
        for step, blocked in zip(STEPS, ("retire-original", "restore-app"), strict=True):
            with self.subTest(step=step):
                failures = []
                run = reader._run
                def trace(argv, **kwargs):
                    try:
                        return run(argv, **kwargs)
                    except reader.Refused as error:
                        failures.append((Path(argv[argv.index("--repo") + 1]), argv[-3:], str(error)))
                        raise

                with patch.object(reader, "_run", side_effect=trace):
                    fixture, result = self.exercise(step)
                expected = fixture.exports / f"{step}-relay" / "repo"
                self.assertEqual(failures, [(expected, ["check", "--read-data", "--quiet"], "restic readback failed")])
                prefix = f"production-pair-reader-{step}"
                self.assertTrue((fixture.directory / (prefix + "-started.json")).is_file())
                self.assertFalse((fixture.directory / (prefix + "-verified.json")).exists())
                self.assertEqual((result["status"], result["failedStep"]), ("failed", step), result)
                self.assertNotIn(blocked, fixture.calls)
                self.assertNotIn("verify-replacement", fixture.calls)
                self.assertEqual(fixture.reads, list(STEPS[:STEPS.index(step)]))


if __name__ == "__main__":
    unittest.main()
