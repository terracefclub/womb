"""Runs only in the standalone synthetic Windmill upgrade proof guest."""
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback
from uuid import UUID

from recovery import inspect

DATABASE = "terrace_windmill"
MIGRATED = "terrace_windmill_upgrade_saved"
SERVER = "terrace-windmill-upgrade-server"
WORKER = "terrace-windmill-upgrade-worker"
RUNTIME_SMOKE = "terrace-windmill-runtime-smoke"
QUIET_TIMEOUT = 10
OLD_PORT = 18001
PORT = 18004
MARKER = Path("/sys/firmware/qemu_fw_cfg/by_name/opt/terrace-windmill-upgrade/raw")
RECEIPT = Path("/run/terrace-windmill-upgrade-receipt.json")
ORIGINAL_RESULT = {"status": "synthetic-per-user-job-ok"}
INPUTS = "/var/lib/terrace-windmill-inputs"
EXPECTED_RESULT = {"status": "synthetic-windmill-upgrade-ok"}
PYTHON_RESULT = {"runtime": "3.12", "rows": 3}
SQLX = """SELECT max(version)::text || ':' || bool_and(success)::text
FROM _sqlx_migrations"""
IDENTITIES = """SELECT md5(jsonb_build_array(
    (SELECT jsonb_agg(jsonb_build_array(email, password_hash, login_type,
          super_admin, disabled, username) ORDER BY email) FROM password),
    (SELECT jsonb_agg(jsonb_build_array(email, username, is_admin, operator, disabled)
          ORDER BY email) FROM usr WHERE workspace_id = 'terrace'),
    (SELECT count(*) FROM workspace WHERE id = 'terrace'))::text)"""
DB_POLICY = """SELECT md5(jsonb_build_array(pg_get_userbyid(datdba), datacl,
    pg_encoding_to_char(encoding), datcollate, datctype)::text)
    FROM pg_database WHERE datname = current_database()"""
LEDGER = """SELECT md5(jsonb_build_array(
    (SELECT jsonb_agg(jsonb_build_array(version, success, encode(checksum, 'hex'))
      ORDER BY version) FROM _sqlx_migrations),
    (SELECT jsonb_agg(name ORDER BY name) FROM windmill_migrations))::text)"""
STAGE = "setup"


def command(*args, timeout=15, capture=False, stdin=None, stdout=None, check=True):
    return subprocess.run(
        args, check=check, timeout=timeout, stdin=stdin or subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else stdout or subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, text=capture,
    )


def pg(program, *args, **options):
    return command("runuser", "-u", "postgres", "--", program, *args, **options)


def sql(query, database=DATABASE):
    return pg("psql", "-wXAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c",
              query, capture=True).stdout.strip()


def snapshot(path):
    with path.open("xb") as archive:
        pg("pg_dump", "--no-password", "--format=custom", "--create", DATABASE,
           stdout=archive, timeout=90)
    assert path.is_file() and path.stat().st_size > 0
    with path.open("rb") as archive:
        pg("pg_restore", "--list", stdin=archive, timeout=20)


def restore(path):
    with path.open("rb") as archive:
        pg("pg_restore", "--no-password", "--exit-on-error", "--create",
           "--dbname=postgres", stdin=archive, timeout=120)


def require_quiet():
    # The previous psql server process or an autovacuum worker can still be
    # listed for a moment. A writer that stays connected must still fail.
    deadline = time.monotonic() + QUIET_TIMEOUT
    while sql(f"SELECT count(*) FROM pg_stat_activity WHERE datname IN ('{DATABASE}', '{MIGRATED}')",
              "postgres") != "0":
        assert time.monotonic() < deadline
        time.sleep(0.2)


def database_oid(name):
    return sql(f"SELECT oid FROM pg_database WHERE datname = '{name}'", "postgres")


def disposable_guest():
    if not __debug__ or os.geteuid() != 0 or MARKER.read_bytes().rstrip(b"\0") != b"synthetic-windmill-upgrade-v1":
        raise RuntimeError("Disposable upgrade guest required")


def destructive_sql(query, expected_oid, database=DATABASE):
    disposable_guest()
    require_quiet()
    assert expected_oid.isdigit() and database_oid(database) == expected_oid
    sql(query, "postgres")


def read_receipt():
    fd = os.open(RECEIPT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        assert info.st_uid == 0 and stat.S_ISREG(info.st_mode) and (info.st_mode & 0o777) == 0o600
        assert 0 < info.st_size <= 4096
        body = stream.read(4097)
        assert len(body) == info.st_size
    receipt = json.loads(body)
    assert receipt["workspace"] == "terrace" and receipt["script"] == "f/sso-rehearsal/proof"
    operator = receipt["operator"]
    assert operator["email"] == "local-member@terrace.invalid"
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", operator["username"])
    assert receipt["privateVariable"] == f"u/{operator['username']}/sso-private"
    assert re.fullmatch(r"[a-f0-9]{64}", receipt["privateDigest"])
    assert receipt["job"] == str(UUID(receipt["job"]))
    assert receipt["resultDigest"] == digest(ORIGINAL_RESULT)
    return receipt


def digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def verify_original(call, receipt):
    prefix = "/w/terrace/"
    status, body = call("GET", prefix + "scripts/get/p/" + receipt["script"])
    assert status == 200
    script = json.loads(body)
    expected_content = "printf '%s\\n' '" + json.dumps(ORIGINAL_RESULT, separators=(",", ":")) + "' > result.json\n"
    assert script["path"] == receipt["script"] and script["language"] == "bash"
    assert script["content"] == expected_content

    status, body = call("GET", prefix + "variables/get_value/" + receipt["privateVariable"])
    assert status == 200
    value = json.loads(body)
    assert isinstance(value, str) and digest(value) == receipt["privateDigest"]

    status, body = call("GET", prefix + "jobs_u/completed/get/" + receipt["job"])
    assert status == 200
    job = json.loads(body)
    assert job["success"] is True and digest(job["result"]) == receipt["resultDigest"]
    assert job["id"] == receipt["job"] and job["script_path"] == receipt["script"]
    assert job["created_by"] == receipt["operator"]["username"] and job["email"] == receipt["operator"]["email"]


def candidate_ports(port):
    rows = command("ss", "-H", "-ltn", f"sport = :{port}", capture=True).stdout.splitlines()
    return {row.split()[3] for row in rows}


def await_server():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        result = command("curl", "--noproxy", "*", "--fail", "--silent",
                         "--connect-timeout", "1", "--max-time", "2",
                         f"http://127.0.0.1:{PORT}/api/version", check=False)
        if result.returncode == 0:
            assert candidate_ports(PORT) == {f"127.0.0.1:{PORT}"}
            return
        time.sleep(1)
    raise TimeoutError


@contextmanager
def candidate(image, mode, *, skip_migration=False):
    name, port = (SERVER, PORT) if mode == "server" else (WORKER, PORT + 1)
    assert not candidate_ports(port)
    assert command("podman", "container", "exists", name, check=False).returncode == 1
    environment = {
        "DATABASE_URL": f"postgresql://{DATABASE}@localhost/{DATABASE}?host=/run/postgresql",
        "DATABASE_CONNECTIONS": "6" if mode == "server" else "4",
        "MODE": mode,
        "PORT": str(port),
        "SERVER_BIND_ADDR": "127.0.0.1",
        "BASE_URL": f"http://127.0.0.1:{PORT}",
        "RUST_LOG": "warn",
        "HOME": "/tmp",
        "NUM_WORKERS": "1",
        "KEEP_JOB_DIR": "false",
        "FAVOR_UNSHARE_PID": "false",
        "DISABLE_NSJAIL": "true",
    }
    if skip_migration:
        environment["SKIP_MIGRATION"] = "true"
    options = [argument for key, value in environment.items() for argument in ("--env", f"{key}={value}")]
    try:
        command(
            "podman", "run", "--detach", "--name", name, "--pull=never",
            "--timeout=230", "--stop-timeout=30", "--log-driver=journald",
            "--network=host", "--userns=host", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=256", "--cpus=1",
            "--memory=1536m", "--user=44123:44123",
            "--tmpfs=/tmp:rw,nodev,nosuid,mode=1777,size=512m,notmpcopyup",
            "--volume=/run/postgresql:/run/postgresql:ro", *options, image,
            timeout=30,
        )
        if mode == "server":
            await_server()
        yield
    except BaseException:
        try:
            stop_candidate(name, port)
        except Exception:
            print("Synthetic Windmill candidate cleanup failed; original failure retained.", file=sys.stderr)
        raise
    else:
        stop_candidate(name, port)


def stop_candidate(name, port):
    # Even if a graceful stop fails or times out, attempt exact-name removal.
    try:
        assert command("podman", "inspect", "--format", "{{.State.Running}}",
                       name, capture=True).stdout.strip() == "true"
        command("podman", "stop", "--time=30", name, timeout=40)
        state = command("podman", "inspect", "--format",
                        "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}",
                        name, capture=True).stdout.strip()
        if state not in {"exited 0 false", "exited 143 false"}:
            raise RuntimeError("candidate failed the shutdown check")
    finally:
        command("podman", "rm", "--force", "--ignore", name, timeout=15)
        assert command("podman", "container", "exists", name, check=False).returncode == 1
        assert not candidate_ports(port)


def runtime_tools_smoke(image):
    """Check candidate CLI tools as its normal user against the local TLS proxy."""
    disposable_guest()
    assert command("podman", "container", "exists", RUNTIME_SMOKE, check=False).returncode == 1
    script = r"""
set -euo pipefail
trap 'exit 61' ERR
python3 -c 'import ssl; assert ssl.OPENSSL_VERSION.startswith("OpenSSL 3.5.10 "), ssl.OPENSSL_VERSION'
trap 'exit 62' ERR
curl -V | python3 -c '
import sys
lines = sys.stdin.read().splitlines()
assert "OpenSSL/3.5.10" in lines[0].split()
protocols = next(line.split()[1:] for line in lines if line.startswith("Protocols:"))
features = next(line.split()[1:] for line in lines if line.startswith("Features:"))
assert "https" in protocols and not {"scp", "sftp"}.intersection(protocols)
assert not {"GSS-API", "GSS-Negotiate", "Kerberos", "SPNEGO"}.intersection(features)'
trap 'exit 63' ERR
git --version >/dev/null
trap 'exit 64' ERR
flock --version >/dev/null
flock -n /tmp/windmill-upgrade-runtime.lock true
trap 'exit 65' ERR
status=$(curl --noproxy '*' --resolve windmill.terrace.invalid:443:127.0.0.1 \
  --cacert /tmp/terrace-guest-ca.pem --silent --show-error --output /dev/null \
  --write-out '%{http_code}' --max-time 5 https://windmill.terrace.invalid/)
case "$status" in 502|503) ;; *) exit 66 ;; esac
"""
    try:
        result = command(
            "podman", "run", "--rm", "--pull=never", "--name", RUNTIME_SMOKE,
            "--network=host", "--userns=host", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=64", "--cpus=1",
            "--memory=512m", "--user=44123:44123",
            "--tmpfs=/tmp:rw,nodev,nosuid,mode=1777,size=32m,notmpcopyup",
            "--volume=/etc/ssl/certs/ca-certificates.crt:/tmp/terrace-guest-ca.pem:ro",
            "--entrypoint=/bin/bash", image, "-euc", script, timeout=45, check=False,
        )
        if result.returncode:
            stage = {61: "Python TLS", 62: "curl features", 63: "Git", 64: "flock",
                     65: "TLS request", 66: "proxy status"}.get(result.returncode, "container")
            print(f"Runtime smoke failed at {stage}.", file=sys.stderr)
            raise RuntimeError
    finally:
        # Podman normally removes --rm containers; clean the exact owned name if
        # the CLI timed out or was interrupted before its cleanup completed.
        if command("podman", "container", "exists", RUNTIME_SMOKE, check=False).returncode == 0:
            try:
                command("podman", "stop", "--ignore", "--time=3", RUNTIME_SMOKE,
                        timeout=8, check=False)
            finally:
                command("podman", "rm", "--force", "--ignore", RUNTIME_SMOKE, timeout=8)
        assert command("podman", "container", "exists", RUNTIME_SMOKE, check=False).returncode == 1


def wait_for_ledger(version, background):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        complete = sql("SELECT count(DISTINCT name) FROM windmill_migrations WHERE name IN ("
                       + ",".join("'" + name + "'" for name in background) + ")")
        if sql(SQLX) == version + ":true" and complete == str(len(background)):
            return
        time.sleep(1)
    raise TimeoutError


def job_result(call, job, expected):
    status, body = call("GET", "/w/terrace/jobs_u/completed/get/" + job)
    if status == 404:
        return False
    assert status == 200
    result = json.loads(body)
    assert result["success"] is True and result["result"] == expected and result["id"] == job
    return True


def run_worker_job(call, language):
    request = {
        "content": "printf '%s\\n' '" + json.dumps(EXPECTED_RESULT) + "' > result.json\n",
        "language": "bash", "args": {}, "path": "f/synthetic/upgrade-proof",
    }
    expected = EXPECTED_RESULT
    if language == "python3":
        expected = PYTHON_RESULT
        request = {
            "content": (
                "import sys\n"
                "def main(rows: list):\n"
                "    return {'runtime': '%d.%d' % sys.version_info[:2], 'rows': len(rows)}\n"
            ),
            "language": language, "args": {"rows": [1, 2, 3]},
            "lock": "# workspace-dependencies-mode: manual\n# py: 3.12\n",
            "path": "f/synthetic/python-upgrade-proof",
        }
    else:
        assert language == "bash"
    status, body = call("POST", "/w/terrace/jobs/run/preview", request)
    assert status == 201
    job = str(UUID(body.decode().strip().strip('"')))
    deadline = time.monotonic() + 60
    while not job_result(call, job, expected):
        assert time.monotonic() < deadline
        time.sleep(0.5)
    return job


def check_candidate_login_gap(call):
    # This candidate instance has no issuer opt-in. Keep the public source's
    # empty provider list and unmatched API routes through upgrade and restore.
    status, body = call("GET", "/oauth/list_logins")
    assert status == 200
    assert json.loads(body) == {"oauth": [], "saml": None, "auto_login": None}
    # Upstream's frontend fallback returns an empty 404 for /api paths.
    for method, path, data in (
        ("GET", "/api/oauth/login/keycloak", None),
        ("POST", "/api/oauth/login_callback/keycloak", {"code": "fixture", "state": "A" * 22}),
    ):
        connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=5)
        try:
            headers = {} if data is None else {"Content-Type": "application/json"}
            connection.request(method, path, body=None if data is None else json.dumps(data), headers=headers)
            response = connection.getresponse()
            assert response.status == 404 and response.read(1) == b""
            assert response.getheader("Location") is None and response.getheader("Set-Cookie") is None
        finally:
            connection.close()


def readback(probe=None, port=PORT):
    sessions = sql("SELECT count(*) FROM token WHERE email = 'admin@windmill.dev'")
    evidence = inspect(INPUTS, port, probe=probe)
    assert sql("SELECT count(*) FROM token WHERE email = 'admin@windmill.dev'") == sessions
    return evidence


def main():
    global STAGE
    image_archive, image, old_version, version, *background = sys.argv[1:]
    disposable_guest()
    original = read_receipt()
    assert len(background) == 3 and len(set(background)) == 3
    assert all(name.isascii() and name.replace("_", "").isalnum() for name in background)
    assert old_version.isascii() and old_version.isdigit()
    assert version.isascii() and version.isdigit() and int(version) > int(old_version)
    require_quiet()
    original_oid = database_oid(DATABASE)
    assert original_oid.isdigit() and database_oid(MIGRATED) == ""
    assert sql(SQLX) == old_version + ":true"
    prior_identity, prior_policy, prior_ledger = (sql(query) for query in (IDENTITIES, DB_POLICY, LEDGER))
    assert all(len(digest) == 32 for digest in (prior_identity, prior_policy, prior_ledger))

    directory = Path(tempfile.mkdtemp(prefix="windmill-upgrade-", dir="/var/lib"))
    try:
        before, after = (directory / filename for filename in ("before.dump", "after.dump"))
        STAGE = "pre-upgrade archive"
        snapshot(before)
        STAGE = "candidate image load"
        command("podman", "load", "--input", image_archive, timeout=180)
        command("podman", "image", "exists", image)
        STAGE = "candidate runtime tools and loopback TLS smoke"
        runtime_tools_smoke(image)

        STAGE = "candidate migration and native readback"
        with candidate(image, "server"):
            wait_for_ledger(version, background)
            assert sql(IDENTITIES) == prior_identity
            migrated_ledger = sql(LEDGER)
            readback(check_candidate_login_gap)
            readback(lambda call: verify_original(call, original))
            with candidate(image, "worker", skip_migration=True):
                STAGE = "candidate Bash job"
                job = readback(lambda call: run_worker_job(call, "bash"))
                STAGE = "candidate Python job"
                python_job = readback(lambda call: run_worker_job(call, "python3"))
                assert python_job != job
                assert candidate_ports(PORT + 1) <= {f"127.0.0.1:{PORT + 1}"}
        require_quiet()

        STAGE = "candidate second start and migrated archive"
        with candidate(image, "server"):
            wait_for_ledger(version, background)
            assert sql(LEDGER) == migrated_ledger and sql(IDENTITIES) == prior_identity
        require_quiet()
        snapshot(after)
        migrated_policy = sql(DB_POLICY)

        STAGE = "migrated archive fresh restore and readback"
        destructive_sql(f"ALTER DATABASE {DATABASE} RENAME TO {MIGRATED}", original_oid)
        restore(after)
        restored_oid = database_oid(DATABASE)
        assert restored_oid.isdigit() and restored_oid != original_oid
        assert sql(DB_POLICY) == migrated_policy and sql(LEDGER) == migrated_ledger
        assert sql(IDENTITIES) == prior_identity
        with candidate(image, "server", skip_migration=True):
            wait_for_ledger(version, background)
            readback(check_candidate_login_gap)
            readback(lambda call: verify_original(call, original))
            readback(lambda call: require_retained_job(call, job, EXPECTED_RESULT))
            readback(lambda call: require_retained_job(call, python_job, PYTHON_RESULT))
            with candidate(image, "worker", skip_migration=True):
                STAGE = "restored Bash job"
                fresh_bash = readback(lambda call: run_worker_job(call, "bash"))
                STAGE = "restored Python job"
                fresh_python = readback(lambda call: run_worker_job(call, "python3"))
                assert len({job, python_job, fresh_bash, fresh_python}) == 4
                assert candidate_ports(PORT + 1) <= {f"127.0.0.1:{PORT + 1}"}
        require_quiet()

        STAGE = "pre-upgrade archive rollback"
        destructive_sql(f"DROP DATABASE {DATABASE}", restored_oid)
        restore(before)
        rolled_back_oid = database_oid(DATABASE)
        assert rolled_back_oid.isdigit() and rolled_back_oid not in (original_oid, restored_oid)
        assert sql(SQLX) == old_version + ":true"
        assert (sql(IDENTITIES), sql(DB_POLICY), sql(LEDGER)) == (prior_identity, prior_policy, prior_ledger)
        destructive_sql(f"DROP DATABASE {MIGRATED}", original_oid, database=MIGRATED)
        assert database_oid(MIGRATED) == ""
        require_quiet()
    except BaseException:
        print("Available Windmill upgrade archives retained inside the disposable guest.", file=sys.stderr)
        raise
    else:
        STAGE = "private archive cleanup"
        shutil.rmtree(directory)


def require_retained_job(call, job, expected):
    assert job_result(call, job, expected)


if __name__ == "__main__":
    try:
        os.umask(0o077)
        if sys.argv[1:] == ["--preflight"]:
            STAGE = "pre-upgrade browser fixture readback"
            disposable_guest()
            original = read_receipt()
            readback(lambda call: verify_original(call, original), port=OLD_PORT)
            print("Original Windmill script, private variable and job readback passed.")
        else:
            main()
            print("Windmill candidate migration, worker, restart, fresh restore and database rollback passed.")
    except BaseException as error:
        line = traceback.extract_tb(error.__traceback__)[-1].lineno
        print(f"Windmill upgrade failed during {STAGE} ({type(error).__name__}, line {line}).", file=sys.stderr)
        sys.exit(1)
