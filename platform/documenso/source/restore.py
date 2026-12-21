"""Fresh database restore for the marked, disposable Documenso candidate VM."""

import os
from pathlib import Path
import subprocess
import tempfile


STAGE = "startup"
DATABASE = "terrace_documenso"
SAVED = "terrace_documenso_source_saved"
MARKER = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/terrace-documenso-restore/raw")
WRITERS = (
    "terrace-documenso.service",
    "terrace-documenso-bootstrap.service",
    "terrace-documenso-migrate.service",
    "terrace-documenso-database.service",
    "keycloak.service",
    "terrace-identity-health.service",
    "terrace-identity-health.timer",
)
POLICY = """
SELECT md5(jsonb_build_array(pg_get_userbyid(datdba), encoding, datlocprovider,
    datcollate, datctype, COALESCE(to_jsonb(db)->>'datlocale', to_jsonb(db)->>'daticulocale'),
    datallowconn, datconnlimit,
    (SELECT array_agg(acl::text ORDER BY acl::text) FROM unnest(datacl) acl),
    (SELECT jsonb_build_array(pg_get_userbyid(nspowner),
        (SELECT array_agg(acl::text ORDER BY acl::text) FROM unnest(nspacl) acl))
     FROM pg_namespace WHERE nspname = 'public'))::text)
FROM pg_database db WHERE datname = current_database()
"""
FIXTURE = """
SELECT md5(jsonb_build_array(
    (SELECT jsonb_agg(row_to_json(u) ORDER BY id) FROM "User" u),
    (SELECT jsonb_agg(row_to_json(e) ORDER BY id) FROM "Envelope" e),
    (SELECT jsonb_agg(row_to_json(m) ORDER BY id) FROM _prisma_migrations m)
)::text)
WHERE (SELECT count(*) FROM "User" WHERE source = 'terrace-approved-bootstrap-v1') = 4
  AND (SELECT count(*) FROM "Envelope" WHERE status = 'COMPLETED') = 1
  AND EXISTS (SELECT FROM _prisma_migrations WHERE finished_at IS NOT NULL)
"""


def command(*args, timeout=10, capture=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL):
    return subprocess.run(
        args, check=True, timeout=timeout, stdin=stdin,
        stdout=subprocess.PIPE if capture else stdout, stderr=subprocess.DEVNULL,
        text=capture, env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
    )


def pg(program, *args, **options):
    return command("runuser", "-u", "postgres", "--", program, "-w",
                   "-h", "/run/postgresql", *args, **options)


def sql(query, database=DATABASE):
    return pg("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database,
              "-c", query, capture=True).stdout.strip()


def database_oid(name):
    return sql(f"SELECT oid FROM pg_database WHERE datname = '{name}'", "postgres")


def require_guest_and_stopped_writers():
    assert os.geteuid() == 0
    assert MARKER.read_bytes().rstrip(b"\0") == b"synthetic-documenso-restore-v1"
    for unit in WRITERS:
        assert command("systemctl", "show", unit, "-p", "ActiveState", "--value",
                       capture=True).stdout.strip() == "inactive"
    assert not command("podman", "ps", "-q", capture=True).stdout.strip()
    assert sql(f"SELECT count(*) FROM pg_stat_activity WHERE datname IN ('{DATABASE}', '{SAVED}')",
               "postgres") == "0"


def require_database():
    assert sql("""
        SELECT count(*) FROM pg_database db JOIN pg_roles r ON db.datdba = r.oid
        WHERE db.datname = current_database() AND db.datname = 'terrace_documenso'
          AND r.rolname = 'terrace_documenso' AND r.rolcanlogin AND NOT r.rolsuper
          AND db.datallowconn
          AND has_database_privilege(r.oid, db.oid, 'CONNECT')
          AND NOT EXISTS (SELECT FROM aclexplode(COALESCE(db.datacl, acldefault('d', db.datdba)))
                          WHERE grantee = 0 AND privilege_type = 'CONNECT')
          AND NOT EXISTS (SELECT FROM pg_namespace n,
                              LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
                          WHERE n.nspname = 'public' AND a.grantee = 0)
        """) == "1"


def restore():
    global STAGE
    STAGE = "guest and source database preflight"
    require_guest_and_stopped_writers()
    require_database()
    original_oid = database_oid(DATABASE)
    assert original_oid.isdecimal() and database_oid(SAVED) == ""
    expected = (sql(POLICY), sql(FIXTURE))
    assert all(len(value) == 32 for value in expected)
    with tempfile.TemporaryDirectory(prefix="documenso-restore-", dir="/run") as private:
        STAGE = "private archive and table-of-contents check"
        archive = Path(private) / "documenso.dump"
        with archive.open("xb") as stream:
            pg("pg_dump", "-Fc", "--create", "-d", DATABASE, stdout=stream, timeout=60)
        assert archive.stat().st_size > 0
        with archive.open("rb") as stream:
            command("pg_restore", "--list", stdin=stream, timeout=15)
        STAGE = "stopped writer and preserved database rename"
        require_guest_and_stopped_writers()
        assert database_oid(DATABASE) == original_oid and database_oid(SAVED) == ""
        sql(f"ALTER DATABASE {DATABASE} RENAME TO {SAVED}", "postgres")
        assert database_oid(DATABASE) == "" and database_oid(SAVED) == original_oid
        STAGE = "fresh database restore"
        with archive.open("rb") as stream:
            pg("pg_restore", "-e", "--create", "-d", "postgres", stdin=stream, timeout=90)
        STAGE = "restored database identity, policy and fixture readback"
        restored_oid = database_oid(DATABASE)
        assert restored_oid.isdecimal() and restored_oid != original_oid
        assert database_oid(SAVED) == original_oid
        require_database()
        assert (sql(POLICY), sql(FIXTURE)) == expected
        require_guest_and_stopped_writers()


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Documenso restore safety checks must be enabled.")
    os.umask(0o077)
    try:
        restore()
    except Exception:
        raise SystemExit(f"Fresh synthetic Documenso database restore failed during {STAGE}.") from None
    print("Fresh synthetic Documenso database restore passed.")
