#!/usr/bin/env python3
"""Run the private candidate5 PostgreSQL TLS test in an offline loopback namespace."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib


REPO = Path(__file__).resolve().parents[2]
LOCK_SHA256 = "61cacc38b560d76670007ffbba69e1f73a9ffb89723ffc7ca3b8f44c0a701eab"
MANIFEST_SHA256 = "e17cdc8f78cd693c4306eb18e0a8c18c39cb8d6e70d0e21da657eb975b4c27dc"
FRONTEND_LOCK_SHA256 = "9f2f312f3369fa6eec4cfaaa4b77b749852f6647bf53cdeaec2607c6006e4e3d"
FRONTEND_MANIFEST_SHA256 = "4419f5c89465a726cf384427beb21243caa3be16957b751c468c9d638e68ad75"
WASM_LOCK_SHA256 = "6612941b80ac4b828fbad4df88ae93373d2a58cf5db0d8cab72172382f78ca27"
FIXTURE_SHA256 = "07617fadf327430d28eb953d2be92e9f6699623513098ad897276a3afe643185"
PACKAGE = "windmill-trigger-postgres"
TARGET = "x86_64-unknown-linux-gnu"
MAX_LOG_BYTES = 96 * 1024**2


class Refused(RuntimeError):
    pass


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def private_dir(path):
    original = Path(path)
    if not original.is_absolute() or original != original.resolve(strict=True):
        raise Refused("path must be absolute and canonical")
    info = original.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or original != original.resolve()):
        raise Refused("directory must be owned and private")
    return original


def overlaps(left, right):
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def clean_path():
    kept = []
    for value in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not value:
            continue
        try:
            resolved = Path(value).resolve(strict=True)
        except OSError:
            continue
        if resolved.is_dir() and (resolved.is_relative_to("/nix/store") or str(resolved) == "/usr/bin"):
            if value not in kept:
                kept.append(value)
    return os.pathsep.join(kept)


def tool(name):
    found = shutil.which(name)
    if not found:
        raise Refused("pre-provisioned tool unavailable")
    resolved = Path(found).resolve(strict=True)
    if not resolved.is_file() or not resolved.is_relative_to("/nix/store"):
        raise Refused("tools must come from the pre-provisioned Nix environment")
    return resolved


def version_is(name, expected):
    executable = tool(name)
    result = subprocess.run([str(executable), "--version"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={"PATH": clean_path()}, timeout=10, check=False)
    if result.returncode != 0:
        raise Refused("tool version check failed")
    value = result.stdout.decode("ascii", "replace").strip()
    if value != expected and not (name == "mold" and value == expected + " (compatible with GNU ld)"):
        raise Refused("tool version does not match reviewed runtime")
    return executable


def candidate(source):
    source = private_dir(source)
    if source == REPO or source.is_relative_to(REPO) or REPO.is_relative_to(source):
        raise Refused("candidate source must be separate from the Womb worktree")
    if os.path.lexists(source / ".git"):
        raise Refused("candidate source must be a disposable archive workspace without Git metadata")
    backend = source / "backend"
    locked_files = {
        backend / "Cargo.toml": MANIFEST_SHA256,
        backend / "Cargo.lock": LOCK_SHA256,
        backend / "parsers/windmill-parser-wasm/Cargo.lock": WASM_LOCK_SHA256,
        source / "frontend/package.json": FRONTEND_MANIFEST_SHA256,
        source / "frontend/package-lock.json": FRONTEND_LOCK_SHA256,
    }
    for path, expected in locked_files.items():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Refused("candidate Cargo input shape rejected")
        if sha256(path) != expected:
            raise Refused("candidate5 source hash mismatch")
    return source, backend, locked_files


def install_fixture(source):
    fixture = Path(__file__).resolve().parent / "trigger_tls.rs"
    if sha256(fixture) != FIXTURE_SHA256:
        raise Refused("reviewed Rust integration fixture changed")
    test_dir = source / "backend/windmill-trigger-postgres/tests"
    created_dir = False
    if not test_dir.exists():
        test_dir.mkdir(mode=0o700)
        created_dir = True
    info = test_dir.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise Refused("integration test directory rejected")
    target = test_dir / "trigger_tls.rs"
    if os.path.lexists(target):
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or sha256(target) != FIXTURE_SHA256:
            raise Refused("existing integration fixture differs")
        return target, False, created_dir
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(fixture.read_bytes())
        stream.flush()
        os.fsync(stream.fileno())
    return target, True, created_dir


def runtime_env(scratch, cargo_home, target_dir):
    home = scratch / "home"
    for path in (home, home / ".config", home / ".cache"):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {
        "PATH": clean_path(),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "CARGO_HOME": str(cargo_home),
        "CARGO_TARGET_DIR": str(target_dir),
        "CARGO_NET_OFFLINE": "true",
        "CARGO_NET_RETRY": "0",
        "CARGO_REGISTRIES_CRATES_IO_PROTOCOL": "sparse",
        "SQLX_OFFLINE": "true",
        "CARGO_TERM_COLOR": "never",
        "RUST_BACKTRACE": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    # The Nix OpenSSL development output lives outside the compiler search path.
    dirs = os.environ.get("PKG_CONFIG_PATH", "").split(os.pathsep)
    if dirs and all(p.startswith("/nix/store/") and Path(p).resolve().is_relative_to("/nix/store")
                    and Path(p).is_dir() for p in dirs):
        env["PKG_CONFIG_PATH"] = os.pathsep.join(dirs)
    return env


def run_bounded(argv, *, cwd, env, out, err, timeout):
    start = time.monotonic()
    with out.open("xb") as stdout, err.open("xb") as stderr:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                   stdout=stdout, stderr=stderr, start_new_session=True)
        reason = None
        while process.poll() is None:
            if time.monotonic() - start > timeout:
                reason = "command timeout"
            elif out.stat().st_size > MAX_LOG_BYTES or err.stat().st_size > MAX_LOG_BYTES:
                reason = "command log limit"
            if reason:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                raise Refused(reason)
            time.sleep(1)
    if process.returncode != 0:
        raise Refused("offline integration command failed")
    if out.stat().st_size > MAX_LOG_BYTES or err.stat().st_size > MAX_LOG_BYTES:
        raise Refused("command log limit")


def local_command(argv, env, *, cwd, timeout=30):
    result = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=timeout, check=False)
    if result.returncode != 0:
        raise Refused("local test fixture command failed")


def loopback_only():
    names = [name for _index, name in socket.if_nameindex()]
    if names != ["lo"]:
        raise Refused("run only in a private network namespace exposing loopback")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def pg_quote(path):
    value = str(path)
    if "'" in value or "\x00" in value:
        raise Refused("temporary PostgreSQL path rejected")
    return "'" + value + "'"


def setup_database(scratch, env):
    tools = {name: tool(name) for name in ("openssl", "initdb", "pg_ctl", "postgres", "psql")}
    for name in ("initdb", "pg_ctl", "postgres", "psql"):
        expected = "PostgreSQL) 18.7"
        result = subprocess.run([str(tools[name]), "--version"], env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=10, check=False)
        if result.returncode != 0 or expected not in result.stdout.decode("ascii", "replace"):
            raise Refused("PostgreSQL must be the pre-provisioned 18.7 runtime")

    db = scratch / "postgres"
    password_file = scratch / "postgres-password"
    password_file.write_text(secrets.token_hex(32) + "\n")
    password_file.chmod(0o600)
    for name in ("correct", "wrong"):
        local_command([str(tools["openssl"]), "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                       "-days", "1", "-subj", "/CN=windmill-test-" + name,
                       "-addext", "basicConstraints=critical,CA:TRUE",
                       "-keyout", name + ".key", "-out", name + ".pem"], env,
                      cwd=scratch, timeout=30)
        (scratch / (name + ".key")).chmod(0o600)
        (scratch / (name + ".pem")).chmod(0o600)
    local_command([str(tools["openssl"]), "req", "-new", "-newkey", "rsa:2048", "-nodes",
                   "-subj", "/CN=127.0.0.1", "-keyout", "server.key", "-out", "server.csr"],
                  env, cwd=scratch, timeout=30)
    (scratch / "server.key").chmod(0o600)
    (scratch / "server-ext").write_text(
        "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
        "basicConstraints=critical,CA:FALSE\n"
    )
    local_command([str(tools["openssl"]), "x509", "-req", "-in", "server.csr", "-out",
                   "server.crt", "-days", "1", "-CA", "correct.pem", "-CAkey", "correct.key",
                   "-CAcreateserial", "-extfile", "server-ext"], env, cwd=scratch, timeout=30)
    port = free_port()
    local_command([str(tools["initdb"]), "--no-locale", "-E", "UTF8", "-D", str(db),
                   "--username=fixture", "--auth-local=trust", "--auth-host=scram-sha-256",
                   "--pwfile", str(password_file)], env, cwd=scratch, timeout=60)
    (db / "pg_hba.conf").write_text(
        "local all all trust\n"
        "hostssl all all 127.0.0.1/32 scram-sha-256\n"
        "hostssl replication all 127.0.0.1/32 scram-sha-256\n"
    )
    with (db / "postgresql.conf").open("a") as stream:
        stream.write(
            "\nlisten_addresses='127.0.0.1'\n"
            f"port={port}\n"
            f"unix_socket_directories={pg_quote(scratch)}\n"
            "ssl=on\n"
            f"ssl_cert_file={pg_quote(scratch / 'server.crt')}\n"
            f"ssl_key_file={pg_quote(scratch / 'server.key')}\n"
            "wal_level=logical\n"
            "max_replication_slots=4\n"
        )
    return tools, db, password_file, port


def verify_candidate_paths(source, cargo_home, target_dir):
    source, cargo_home, target_dir = (private_dir(source), private_dir(cargo_home), private_dir(target_dir))
    paths = (source, cargo_home, target_dir)
    if any(overlaps(a, b) for index, a in enumerate(paths) for b in paths[index + 1:]):
        raise Refused("source, Cargo home and target must be separate private paths")
    if any(path == REPO or path.is_relative_to(REPO) or REPO.is_relative_to(path) for path in paths):
        raise Refused("test inputs must not overlap the Womb worktree")
    for path in paths:
        for ancestor in (path, *path.parents):
            if os.path.lexists(ancestor / ".git"):
                raise Refused("test inputs must be outside all Git worktrees")
    user_cargo = (Path.home() / ".cargo").resolve()
    if cargo_home == user_cargo or cargo_home.is_relative_to(user_cargo):
        raise Refused("shared user Cargo cache is not accepted")
    if os.path.lexists(cargo_home / "config") or os.path.lexists(cargo_home / "config.toml"):
        raise Refused("private Cargo home must not contain user configuration")
    if any(os.path.lexists(cargo_home / name) for name in ("credentials", "credentials.toml", ".credentials.toml")):
        raise Refused("private Cargo home must not contain credentials")
    if not (cargo_home / "registry").is_dir() or not (cargo_home / "git").is_dir():
        raise Refused("prewarmed private Cargo cache is incomplete")
    backend_manifest = source / "backend/Cargo.toml"
    package = source / "backend/windmill-trigger-postgres/Cargo.toml"
    try:
        workspace_doc = tomllib.loads(backend_manifest.read_text())
    except (ValueError, UnicodeError):
        raise Refused("workspace manifest parse rejected") from None
    package_info = package.lstat()
    if not stat.S_ISREG(package_info.st_mode) or package_info.st_nlink != 1:
        raise Refused("focused package manifest rejected")
    try:
        package_doc = tomllib.loads(package.read_text())
    except (ValueError, UnicodeError):
        raise Refused("focused package manifest parse rejected") from None
    if (package_doc.get("package", {}).get("name") != PACKAGE
            or package_doc.get("package", {}).get("version") != {"workspace": True}
            or workspace_doc.get("workspace", {}).get("package", {}).get("version") != "1.917.0"):
        raise Refused("focused package identity mismatch")
    return source, cargo_home, target_dir


def run(args):
    loopback_only()
    source, backend, locked_files = candidate(args.source)
    source, cargo_home, target_dir = verify_candidate_paths(source, args.cargo_home, args.target_dir)
    if shutil.disk_usage(target_dir).free < 2 * 1024**3:
        raise Refused("insufficient free test target space")

    fixture, inserted, made_tests_dir = install_fixture(source)
    original_cwd = Path.cwd()
    passed = False
    try:
        with tempfile.TemporaryDirectory(prefix="windmill-pgtest-", dir="/tmp") as temp:
            scratch = private_dir(Path(temp))
            logs = scratch / "logs"
            logs.mkdir(mode=0o700)
            env = runtime_env(scratch, cargo_home, target_dir)
            cargo = version_is("cargo", "cargo 1.97.0 (c980f4866 2026-06-30)")
            version_is("rustc", "rustc 1.97.1 (8bab26f4f 2026-07-14) (built from a source tarball)")
            version_is("mold", "mold 3.0.0")
            for name in ("clang", "openssl", "initdb", "pg_ctl", "postgres", "psql"):
                tool(name)
            command = [str(cargo), "test", "--locked", "--offline", "--target", TARGET,
                       "-j", "2", "-p", PACKAGE, "--test", "trigger_tls"]
            os.chdir(scratch)
            run_bounded(command + ["--no-run"], cwd=backend, env=env,
                        out=logs / "compile.stdout", err=logs / "compile.stderr",
                        timeout=600)
            tools, db, password_file, port = setup_database(scratch, env)
            env.update({
                "TERRACE_TEST_PG_USER": "fixture",
                "TERRACE_TEST_PG_DATABASE": "postgres",
                "TERRACE_TEST_PG_PORT": str(port),
                "TERRACE_TEST_PG_PASSWORD_FILE": str(password_file),
                "TERRACE_TEST_PG_CA_FILE": str(scratch / "correct.pem"),
                "TERRACE_TEST_PG_WRONG_CA_FILE": str(scratch / "wrong.pem"),
            })
            try:
                local_command([str(tools["pg_ctl"]), "-D", str(db), "-l", str(scratch / "pg.log"),
                               "-w", "-t", "15", "start"], env, cwd=scratch, timeout=25)
                run_bounded(command + ["--", "--test-threads=1"], cwd=backend, env=env,
                            out=logs / "test.stdout", err=logs / "test.stderr",
                            timeout=120)
                output = (logs / "test.stdout").read_text(errors="replace")
                if "1 passed; 0 failed; 0 ignored;" not in output:
                    raise Refused("integration test did not report its expected single pass")
                check = subprocess.run(
                    [str(tools["psql"]), "-X", "-h", str(scratch), "-U", "fixture", "-p", str(port),
                     "-d", "postgres", "-Atqc", "select count(*) from pg_replication_slots"],
                    cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=10, check=False,
                )
                if check.returncode != 0 or check.stdout.strip() != b"0":
                    raise Refused("logical replication slot cleanup check failed")
                if any(sha256(path) != expected for path, expected in locked_files.items()):
                    raise Refused("candidate source changed during integration test")
                passed = True
            finally:
                if os.path.lexists(db / "postmaster.pid"):
                    local_command([str(tools["pg_ctl"]), "-D", str(db), "stop", "-m", "fast",
                                   "-w", "-t", "15"], env, cwd=scratch, timeout=25)
                if os.path.lexists(db / "postmaster.pid"):
                    raise Refused("temporary PostgreSQL did not stop cleanly")
    finally:
        os.chdir(original_cwd)
        if inserted and os.path.lexists(fixture):
            fixture.unlink()
        if made_tests_dir:
            try:
                fixture.parent.rmdir()
            except OSError:
                pass
        if any(sha256(path) != expected for path, expected in locked_files.items()):
            raise Refused("candidate source changed during integration test")
    if passed:
        print("windmill-postgres-test passed", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True,
                        help="private disposable candidate5 Windmill source tree")
    parser.add_argument("--cargo-home", type=Path, required=True,
                        help="private prewarmed Cargo cache, never a user Cargo home")
    parser.add_argument("--target-dir", type=Path, required=True,
                        help="private isolated target directory")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        run(args)
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, Refused):
        tb = sys.exc_info()[2]
        while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename == __file__:
            tb = tb.tb_next
        print(f"Windmill PostgreSQL test failed at line {tb.tb_lineno}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
