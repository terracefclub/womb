"""Bounded PostgreSQL phases for the disposable Windmill CE upgrade proof."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import traceback

import upgrade


STATE = Path("/var/lib/terrace-windmill-ce-proof")
ORIGINAL_VERSION = "20261102180907"
CE_VERSION = "20261216223540"
BACKGROUND = (
    "retire_legacy_hub_sync_script",
    "audit_partitioned_workspace_operation_index",
    "retire_legacy_audit_table",
)
CONTAINERS = tuple(
    f"{prefix}-{mode}"
    for prefix in ("terrace-windmill", "terrace-ce-windmill")
    for mode in ("server", "worker")
)
MIGRATION_CONTAINERS = ("terrace-ce-windmill-migrate", "terrace-windmill-migration")
UNITS = tuple(f"podman-{name}.service" for name in CONTAINERS) + (
    "terrace-ce-windmill-bootstrap.service", "terrace-windmill-bootstrap.service",
    "podman-terrace-ce-windmill-migrate.service", "terrace-windmill-migrate.service",
)
STOPPED = {"LoadState=loaded", "ActiveState=inactive", "MainPID=0", "ControlPID=0"}
STATE_OWNER = 0


def require_stopped():
    for unit in UNITS:
        status = upgrade.command(
            "systemctl", "show", "--property=LoadState,ActiveState,MainPID,ControlPID",
            unit, timeout=5, capture=True,
        ).stdout.splitlines()
        assert len(status) == len(STOPPED) and set(status) == STOPPED
    running = upgrade.command(
        "podman", "ps", "--format", "{{.Names}}", timeout=5, capture=True,
    ).stdout.splitlines()
    assert set(CONTAINERS + MIGRATION_CONTAINERS).isdisjoint(running)
    upgrade.require_quiet()


def state_of(database=upgrade.DATABASE):
    state = {"oid": upgrade.database_oid(database)}
    assert re.fullmatch(r"[1-9][0-9]*", state["oid"])
    for key, query in (
        ("identities", upgrade.IDENTITIES), ("policy", upgrade.DB_POLICY),
        ("ledger", upgrade.LEDGER),
    ):
        state[key] = upgrade.sql(query, database)
        assert re.fullmatch(r"[0-9a-f]{32}", state[key])
    return state


def require_version(version):
    # At these checkpoints the writers are stopped. The ledger must already
    # contain the successful foreground and background migrations.
    assert upgrade.sql(upgrade.SQLX) == version + ":true"
    migrations = upgrade.sql("SELECT name FROM windmill_migrations ORDER BY name")
    # Windmill also records historical migrations. Require the complete active
    # set. The full ledger fingerprint above includes every historical row.
    assert set(BACKGROUND).issubset(migrations.splitlines())


def require_private(path):
    info = path.lstat()
    assert stat.S_ISREG(info.st_mode) and info.st_uid == STATE_OWNER
    assert stat.S_IMODE(info.st_mode) == 0o600
    return info.st_size


def archive_hash(path):
    assert require_private(path) > 0
    with path.open("rb") as archive:
        return hashlib.file_digest(archive, "sha256").hexdigest()


def read_state(path, keys):
    assert 0 < require_private(path) <= 4096
    with path.open("rb") as source:
        state = json.load(source)
    assert isinstance(state, dict) and set(state) == set(keys)
    for name, pattern in keys.items():
        assert isinstance(state[name], str) and re.fullmatch(pattern, state[name])
    return state


def save(directory):
    require_version(ORIGINAL_VERSION)
    before = state_of()
    assert upgrade.database_oid(upgrade.MIGRATED) == ""
    archive = directory / "before.dump"
    upgrade.snapshot(archive)
    require_stopped()
    assert state_of() == before
    with (directory / "saved.json").open("x") as receipt:
        json.dump({**before, "archive": archive_hash(archive)}, receipt)


SAVED_KEYS = {
    "oid": r"[1-9][0-9]*",
    "identities": r"[0-9a-f]{32}",
    "policy": r"[0-9a-f]{32}",
    "ledger": r"[0-9a-f]{32}",
    "archive": r"[0-9a-f]{64}",
}


def restore(directory):
    saved = read_state(directory / "saved.json", SAVED_KEYS)
    assert archive_hash(directory / "before.dump") == saved["archive"]
    require_version(CE_VERSION)
    migrated = state_of()
    assert migrated["oid"] == saved["oid"]
    assert migrated["identities"] == saved["identities"]
    assert migrated["policy"] == saved["policy"]
    assert migrated["ledger"] != saved["ledger"]
    assert upgrade.database_oid(upgrade.MIGRATED) == ""

    archive = directory / "after.dump"
    upgrade.snapshot(archive)
    require_stopped()
    assert state_of() == migrated and upgrade.database_oid(upgrade.MIGRATED) == ""
    upgrade.destructive_sql(
        f"ALTER DATABASE {upgrade.DATABASE} RENAME TO {upgrade.MIGRATED}", migrated["oid"],
    )
    assert upgrade.database_oid(upgrade.DATABASE) == ""
    assert upgrade.database_oid(upgrade.MIGRATED) == migrated["oid"]
    upgrade.restore(archive)

    require_stopped()
    require_version(CE_VERSION)
    restored = state_of()
    assert restored["oid"] != migrated["oid"]
    assert restored == {**migrated, "oid": restored["oid"]}
    with (directory / "restored.json").open("x") as receipt:
        json.dump({"oid": restored["oid"], "ledger": restored["ledger"]}, receipt)


def rollback(directory):
    saved = read_state(directory / "saved.json", SAVED_KEYS)
    restored = read_state(directory / "restored.json", {"oid": SAVED_KEYS["oid"], "ledger": SAVED_KEYS["ledger"]})
    archive = directory / "before.dump"
    assert archive_hash(archive) == saved["archive"]
    require_version(CE_VERSION)
    current = state_of()
    assert current["oid"] == restored["oid"] and restored["oid"] != saved["oid"]
    # Approval removal changes the current identity fingerprint, while the
    # retired pre-restore CE copy must still match the original identity state.
    assert current["policy"] == saved["policy"] and current["ledger"] == restored["ledger"]
    assert state_of(upgrade.MIGRATED) == {
        "oid": saved["oid"], "identities": saved["identities"],
        "policy": saved["policy"], "ledger": restored["ledger"],
    }

    require_stopped()
    upgrade.destructive_sql(f"DROP DATABASE {upgrade.DATABASE}", restored["oid"])
    assert upgrade.database_oid(upgrade.DATABASE) == ""
    upgrade.restore(archive)
    require_stopped()
    require_version(ORIGINAL_VERSION)
    rolled_back = state_of()
    assert rolled_back["oid"] not in (saved["oid"], restored["oid"])
    assert rolled_back["identities"] == saved["identities"]
    assert rolled_back["policy"] == saved["policy"] and rolled_back["ledger"] == saved["ledger"]
    upgrade.destructive_sql(f"DROP DATABASE {upgrade.MIGRATED}", saved["oid"], database=upgrade.MIGRATED)
    assert upgrade.database_oid(upgrade.MIGRATED) == ""
    require_stopped()

    for name in ("before.dump", "after.dump", "saved.json", "restored.json"):
        (directory / name).unlink()
    directory.rmdir()


PHASES = {"save": save, "restore": restore, "rollback": rollback}


def run(phase):
    upgrade.disposable_guest()
    require_stopped()
    if phase == "save":
        STATE.mkdir(mode=0o700)
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        assert info.st_uid == STATE_OWNER and stat.S_IMODE(info.st_mode) == 0o700
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require_stopped()
        PHASES[phase](STATE)
    finally:
        os.close(fd)


def main(args):
    if len(args) != 1 or args[0] not in PHASES:
        print("Windmill CE recovery requires save, restore or rollback.", file=sys.stderr)
        return 2
    phase = args[0]
    os.umask(0o077)
    try:
        run(phase)
    except Exception as error:
        # A local source location is useful without logging command arguments,
        # SQL, paths, or exception text from the private guest.
        line = next(frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                    if frame.filename == __file__)
        print(f"Windmill CE {phase} failed at line {line}. Private diagnostics suppressed.", file=sys.stderr)
        return 1
    print(f"Windmill CE {phase} passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
