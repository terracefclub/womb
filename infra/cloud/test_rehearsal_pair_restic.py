"""Bounded synthetic pair rehearsal and portable, cacheless readback. No provider access."""

from dataclasses import asdict, replace
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_rehearsal_production_pair import LocalPair, file_hash, inventory, pair

ROLES = tuple(pair.ROLE_DATA)
TIMEOUT = 40


def restic(root, role, *args, writer=None, password=None):
    repository = root / "storage" / role
    password = password or root / "escrow" / role
    command = ["restic", "--no-cache", "--repo", str(repository), "--password-file", str(password)]
    if writer is None:
        command.append("--no-lock")
    result = subprocess.run([*command, *args], cwd=writer or root, env={"PATH": os.environ["PATH"]},
                            timeout=TIMEOUT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    pair.require(result.returncode == 0, "restic operation failed")
    return result.stdout


def identify(root, role):
    records = pair.lease.parse_json(restic(root, role, "snapshots", "--json"))
    pair.require(isinstance(records, list) and len(records) == 1, "expected one disposable snapshot")
    record = records[0]
    pair.require(record["hostname"] == role and record["tags"] == ["terrace"]
                 and pair.is_digest(record["id"]), "unexpected snapshot identity")
    return record["id"]


def verify(root, snapshot, destination):
    role = snapshot.host.role
    pair.require(role in ROLES and snapshot.host.phase == "original" and pair.is_digest(snapshot.snapshot_id),
                 "unexpected original role or snapshot")
    config = root / "storage" / role / "config"
    password = root / "escrow" / role
    pair.lease.read_private(password, 256)
    pair.require(file_hash(config) == snapshot.repository_config_sha256
                 and file_hash(password) == snapshot.escrow_sha256, "repository or escrow changed")
    pair.require(identify(root, role) == snapshot.snapshot_id, "snapshot changed")
    restic(root, role, "check", "--read-data")
    destination.mkdir(mode=0o700)
    restic(root, role, "restore", snapshot.snapshot_id, "--target", str(destination), "--verify")
    pair.require({p.name for p in destination.iterdir()} == set(pair.ROLE_DATA[role]), "unexpected restored files")
    state = {}
    for name in pair.ROLE_DATA[role]:
        path = destination / name
        pair.require(path.is_file() and not path.is_symlink(), "unsafe restored file")
        state[name] = file_hash(path)
    pair.require(pair.digest(state) == snapshot.state_sha256, "restored content changed")
    return state


class EncryptedPair(LocalPair):
    def __init__(self, root):
        super().__init__(root)
        self.bundle = root / "bundle"
        self.bundle.mkdir(mode=0o700)
        for name in ("escrow", "storage"):
            (self.bundle / name).mkdir(mode=0o700)
        self.snapshots = []

    def _op_backup(self, _call, host, capture):
        role = host.role
        password = self.bundle / "escrow" / role
        with os.fdopen(os.open(password, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(secrets.token_hex(32) + "\n")
        source = self.disk(host)
        restic(self.bundle, role, "init", writer=source)
        restic(self.bundle, role, "backup", "--host", role, "--tag", "terrace", *pair.ROLE_DATA[role], writer=source)
        snapshot = pair.Snapshot(host, self.plan.storage_scope, identify(self.bundle, role),
                                 file_hash(self.bundle / "storage" / role / "config"), file_hash(password),
                                 pair.digest(capture.state[role]), capture.last_writes[role], self.at)
        self.snapshots.append(snapshot)
        return snapshot

    def _op_readback(self, call, snapshots):
        for snapshot in snapshots:
            with tempfile.TemporaryDirectory(dir=self.reader) as tmp:
                verify(self.bundle, snapshot, Path(tmp) / "blank")
        self.reads.append(call.step)
        return pair.Readback(self.plan.reader_scope, snapshots, True)

    def _op_restore(self, _call, host, snapshot):
        disk = self.disk(host)
        with tempfile.TemporaryDirectory(dir=self.reader) as tmp:
            blank = Path(tmp) / "blank"
            verify(self.bundle, snapshot, blank)
            for name in pair.ROLE_DATA[host.role]:
                (blank / name).rename(disk / name)
        return pair.Restored(host, snapshot, self.state(host), (disk / "writers-held").is_file())


def produce(destination):
    pair.lease.private_directory(destination.parent)
    pair.require(destination == destination.resolve(), "non-canonical output")
    destination.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=destination) as tmp:
        fixture = EncryptedPair(Path(tmp))
        result = fixture.execute()
        pair.require(result["status"] == "passed" and fixture.api.inventory() == inventory()
                     and not fixture.armed and not any(fixture.disks.iterdir())
                     and fixture.reads == ["check-before-retire", "check-before-restore"],
                     "encrypted pair rehearsal failed")
        pair.lease.write_private(fixture.bundle / "snapshots.json", [asdict(item) for item in fixture.snapshots])
        fixture.bundle.rename(destination / "bundle")
    return file_hash(destination / "bundle/snapshots.json")


def recover(root, expected):
    root = pair.lease.private_directory(root)
    pair.require(root == root.resolve(), "non-canonical bundle")
    raw = pair.lease.read_private(root / "snapshots.json", 8192)
    pair.require(hashlib.sha256(raw).hexdigest() == expected, "snapshot manifest changed")
    records = pair.lease.parse_json(raw)
    pair.require(isinstance(records, list) and len(records) == len(ROLES), "wrong number of records")
    for directory in (root / "storage", root / "escrow"):
        pair.lease.private_directory(directory)
        pair.require({item.name for item in directory.iterdir()} == set(ROLES), "unexpected role")
    for role in ROLES:
        repo = root / "storage" / role
        pair.require(repo.is_dir() and not repo.is_symlink(), "expected local repository")
        for item in repo.rglob("*"):
            pair.require(not item.is_symlink() and (item.is_dir() or item.is_file() and item.stat().st_nlink == 1),
                         "unsafe repository entry")
    snapshots = [pair.Snapshot(**{**row, "host": pair.Host(**row["host"])}) for row in records]
    pair.require(tuple(s.host.role for s in snapshots) == ROLES and
                 len({s.snapshot_id for s in snapshots}) == len(ROLES), "missing or duplicate role")
    with tempfile.TemporaryDirectory() as tmp:
        for snapshot in snapshots:
            verify(root, snapshot, Path(tmp) / snapshot.host.role)
    return snapshots


class ResticRecovery(unittest.TestCase):
    def test_wrong_role_and_short_id_refused_before_invoking_restic(self):
        host = pair.Host("original", "app", 1, 2)
        snapshot = pair.Snapshot(host, "a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, 1, 2)
        for bad in (replace(snapshot, snapshot_id="latest"), replace(snapshot, snapshot_id="b" * 8),
                    replace(snapshot, host=replace(host, role="../app"))):
            with self.assertRaises(pair.Refused):
                verify(Path("/missing"), bad, Path("/missing"))

    @unittest.skipUnless(shutil.which("restic"), "run the encrypted integration in the Womb shell")
    def test_pair_survives_source_loss_and_rejects_wrong_key_corruption_and_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            digest = produce(parent / "source")
            root = parent / "reader"
            shutil.copytree(parent / "source/bundle", root)
            shutil.rmtree(parent / "source")
            with self.assertRaises(pair.Refused):
                recover(root, "0" * 64)
            app, relay = recover(root, digest)
            with self.assertRaises(pair.Refused):
                restic(root, "app", "snapshots", "--json", password=root / "escrow/relay")
            for bad in (replace(app, escrow_sha256=relay.escrow_sha256),
                        replace(app, repository_config_sha256=relay.repository_config_sha256),
                        replace(app, snapshot_id=relay.snapshot_id), replace(app, state_sha256=relay.state_sha256)):
                with tempfile.TemporaryDirectory() as target, self.assertRaises(pair.Refused):
                    verify(root, bad, Path(target) / "blank")
            pack = next((root / "storage/app/data").glob("*/*"))
            pack.chmod(0o600)
            pack.write_bytes(b"corrupt")
            with self.assertRaises(pair.Refused):
                recover(root, digest)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:2] in (["produce"], ["recover"]):
        try:
            pair.require(len(sys.argv) == (3 if sys.argv[1] == "produce" else 4), "wrong argument count")
            path = Path(sys.argv[2]).absolute()
            if sys.argv[1] == "produce":
                print(produce(path))
            else:
                recover(path, sys.argv[3])
                print("PASS synthetic app and relay restore")
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            sys.exit("Synthetic pair verification failed")
    else:
        unittest.main()
