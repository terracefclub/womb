"""Return Windmill to its pre-migration off-site snapshot inside a marked guest.

Windmill's schema only moves forward, so the original release cannot open a
database that the candidate migrated. Everything written after the migration is
absent afterwards. The caller must hold a verified off-site copy of that state.
The snapshot also holds sessions that were ended after it was taken, so the
rollback ends every restored one before Windmill can start.
"""
import os
from pathlib import Path
import re
import sys

import ce_recovery
import upgrade


RESTORED = Path("/var/lib/rehearsal-rollback")
UNITS = ["podman-terrace-windmill-server.service", "podman-terrace-windmill-worker.service",
         "terrace-windmill-bootstrap.service", "terrace-windmill-migrate.service"]
DUMP = RESTORED / "files/var/lib/terrace-backup/dumps/postgresql/terrace_windmill.dump"


def reconciled(report):
    # terrace-backup-restore ends with this exact line only when every row count
    # and file hash of the snapshot matches.
    return report.splitlines()[-1:] == ["RECONCILIATION OK"]


def require_stopped():
    for unit in UNITS:
        state = upgrade.command("systemctl", "show", "--property=LoadState,ActiveState,MainPID,ControlPID", unit,
                                timeout=5, capture=True).stdout.splitlines()
        assert set(state) == ce_recovery.STOPPED, unit
    names = upgrade.command("podman", "ps", "--format", "{{.Names}}", timeout=5, capture=True).stdout
    assert "windmill" not in names
    upgrade.require_quiet()


def end_sessions():
    # The restored snapshot must hold a session, or ending them would prove nothing.
    restored = int(upgrade.sql("SELECT count(*) FROM token"))
    assert restored > 0
    report = upgrade.command("terrace-windmill-end-sessions", timeout=70, capture=True).stdout
    ended = re.fullmatch(r"Ended ([0-9]+) Windmill sessions, tokens and grants\. Everyone signs in again\.\n", report)
    assert ended and int(ended[1]) >= restored
    assert upgrade.sql("SELECT count(*) FROM token") == "0"


def rollback():
    upgrade.disposable_guest()
    require_stopped()
    ce_recovery.require_version(ce_recovery.CE_VERSION)
    assert reconciled((RESTORED / "reconciliation.txt").read_text())
    assert DUMP.is_file() and not DUMP.is_symlink() and DUMP.stat().st_size > 0
    with DUMP.open("rb") as archive:
        upgrade.pg("pg_restore", "--list", stdin=archive, timeout=20)
    current = upgrade.database_oid(upgrade.DATABASE)
    policy = upgrade.sql(upgrade.DB_POLICY)
    upgrade.destructive_sql(f"DROP DATABASE {upgrade.DATABASE}", current)
    upgrade.restore(DUMP)
    require_stopped()
    ce_recovery.require_version(ce_recovery.ORIGINAL_VERSION)
    assert upgrade.database_oid(upgrade.DATABASE) not in ("", current)
    assert upgrade.sql(upgrade.DB_POLICY) == policy
    end_sessions()


if __name__ == "__main__":
    os.umask(0o077)
    try:
        rollback()
    except Exception as error:
        print(f"Windmill off-site rollback failed ({type(error).__name__}). Private diagnostics suppressed.", file=sys.stderr)
        raise SystemExit(1) from None
    print("Windmill off-site rollback passed.")
