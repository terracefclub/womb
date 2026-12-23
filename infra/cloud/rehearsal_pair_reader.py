"""Read and verify one exact snapshot from an exported local restic repository."""

import hashlib
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time

from rehearsal_lease import parse_json, read_private, private_directory

MAX_EXPECTED = 1_048_576
MAX_STDOUT = 1_048_576
MAX_FILES = 100_000
MAX_OPERATION_SECONDS = 3600
MAX_REPOSITORY_ENTRIES = 500_000
RESTIC = "restic"


class Refused(ValueError):
    pass


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _expected_file(path):
    value = parse_json(read_private(path, MAX_EXPECTED))
    return _validate_expected(value)


def _check_running(deadline, interrupted):
    if interrupted():
        raise InterruptedError("readback interrupted")
    if time.monotonic() >= deadline:
        raise TimeoutError("readback deadline exceeded")


def _check_tree(root, deadline, interrupted):
    root = private_directory(root)
    seen = 0
    def walk_error(_error):
        raise Refused("repository traversal failed")

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        _check_running(deadline, interrupted)
        if seen + len(dirs) + len(files) > MAX_REPOSITORY_ENTRIES:
            raise Refused("repository entry count exceeded")
        seen += len(dirs) + len(files)
        base = Path(directory)
        for name in dirs:
            _check_running(deadline, interrupted)
            path = base / name
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise Refused("repository directory rejected")
        for name in files:
            _check_running(deadline, interrupted)
            path = base / name
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                    or info.st_mode & 0o077):
                raise Refused("repository file rejected")
    config = root / "config"
    if not config.is_file() or config.is_symlink():
        raise Refused("repository config missing")


def _hash(path, deadline, interrupted):
    h = hashlib.sha256()
    with path.open("rb") as source:
        while True:
            _check_running(deadline, interrupted)
            block = source.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _run(argv, *, cwd, deadline, interrupted):
    if interrupted():
        raise InterruptedError("readback interrupted")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("readback deadline exceeded")
    process = subprocess.Popen(argv, cwd=cwd, env={"PATH": os.environ["PATH"], "HOME": str(cwd)},
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    try:
        output = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map() or process.poll() is None:
                _check_running(deadline, interrupted)
                remaining = deadline - time.monotonic()
                ready = selector.select(min(remaining, 0.2))
                for key, _ in ready:
                    chunk = os.read(key.fd, min(8192, MAX_STDOUT + 1 - len(output)))
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > MAX_STDOUT:
                        raise Refused("restic output exceeded limit")
        process.wait()
        if process.returncode != 0:
            raise Refused("restic readback failed")
        return bytes(output)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=1)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        raise
    finally:
        process.stdout.close()


def readback(repository, password_file, expected, output, *, timeout=MAX_OPERATION_SECONDS,
             interrupted=lambda: False):
    """Verify an exact local snapshot, restoring into a new directory atomically.

    `expected` is the parsed schema-1 manifest from an authenticated channel. The
    manifest binds host, tag, full snapshot ID, config and escrow hashes, and every
    expected absolute archive path/hash. No backend or arbitrary Restic arguments
    are accepted.
    """
    if type(timeout) not in (int, float) or not 1 <= timeout <= MAX_OPERATION_SECONDS:
        raise Refused("timeout rejected")
    if not isinstance(expected, dict):
        raise Refused("expected manifest rejected")
    # Revalidate caller-supplied mappings with the same strict schema as file input.
    expected = _validate_expected(expected)
    repository, password_file, output = Path(repository), Path(password_file), Path(output)
    deadline = time.monotonic() + timeout
    if not repository.is_absolute() or repository != repository.resolve():
        raise Refused("repository path rejected")
    _check_tree(repository, deadline, interrupted)
    if _hash(repository / "config", deadline, interrupted) != expected["configSha256"]:
        raise Refused("repository config digest mismatch")
    if (not password_file.is_absolute() or password_file != password_file.resolve()
            or os.path.commonpath((str(repository), str(password_file))) == str(repository)):
        raise Refused("escrow path rejected")
    read_private(password_file, 4096)
    if _hash(password_file, deadline, interrupted) != expected["escrowSha256"]:
        raise Refused("escrow digest mismatch")
    parent = private_directory(output.parent)
    if output != output.absolute() or output != output.resolve() or os.path.lexists(output):
        raise Refused("output path must be new and canonical")
    common = os.path.commonpath((str(repository), str(parent)))
    if common == str(repository) or str(output) == str(repository) or os.path.commonpath((str(repository), str(output))) == str(output):
        raise Refused("output overlaps repository")
    scratch = Path(tempfile.mkdtemp(prefix=".pair-readback-", dir=parent))
    try:
        common = [RESTIC, "--no-cache", "--no-lock", "--repo", str(repository), "--password-file", str(password_file)]
        # restic refuses filters with an explicit ID; host and tag are checked below.
        result = _run([*common, "snapshots", "--json", expected["snapshotId"]],
                      cwd=scratch, deadline=deadline, interrupted=interrupted)
        try:
            snapshots = parse_json(result)
        except (ValueError, TypeError, RecursionError):
            raise Refused("restic snapshot listing rejected") from None
        if (not isinstance(snapshots, list) or len(snapshots) != 1 or not isinstance(snapshots[0], dict)
                or snapshots[0].get("id") != expected["snapshotId"]
                or snapshots[0].get("hostname") != expected["host"]
                or snapshots[0].get("tags") != [expected["tag"]]):
            raise Refused("exact restic snapshot identity mismatch")
        _run([*common, "check", "--read-data", "--quiet"], cwd=scratch, deadline=deadline, interrupted=interrupted)
        restore = scratch / "restored"
        restore.mkdir(mode=0o700)
        _run([*common, "restore", expected["snapshotId"], "--target", str(restore), "--verify", "--quiet"],
             cwd=scratch, deadline=deadline, interrupted=interrupted)
        actual = {}
        def restore_walk_error(_error):
            raise Refused("restored tree traversal failed")

        for directory, dirs, files in os.walk(restore, followlinks=False, onerror=restore_walk_error):
            _check_running(deadline, interrupted)
            base = Path(directory)
            for name in dirs:
                _check_running(deadline, interrupted)
                path = base / name
                if path.is_symlink():
                    raise Refused("restored directory link rejected")
            for name in files:
                _check_running(deadline, interrupted)
                path = base / name
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise Refused("restored file type rejected")
                actual[path.relative_to(restore).as_posix()] = _hash(path, deadline, interrupted)
                if len(actual) > MAX_FILES:
                    raise Refused("restored file count exceeded")
        expected_paths = {PurePosixPath(name).as_posix().lstrip("/"): digest
                          for name, digest in expected["files"].items()}
        if actual != expected_paths:
            raise Refused("restored content manifest mismatch")
        if os.path.lexists(output):
            raise Refused("output appeared before publication")
        os.replace(restore, output)
        directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return {"host": expected["host"], "tag": expected["tag"], "snapshotId": expected["snapshotId"],
                "files": len(actual), "status": "verified", "output": str(output)}
    finally:
        if scratch.exists():
            shutil.rmtree(scratch)


def _validate_expected(value):
    if (not isinstance(value, dict) or
            value.keys() != {"schema", "host", "tag", "snapshotId", "configSha256", "escrowSha256", "files"}):
        raise Refused("expected manifest rejected")
    if (type(value["schema"]) is not int or value["schema"] != 1
            or not isinstance(value["host"], str) or value["host"] not in {"app", "relay"}
            or value["tag"] != "terrace" or not _digest(value["snapshotId"])
            or not _digest(value["configSha256"]) or not _digest(value["escrowSha256"])
            or not isinstance(value["files"], dict) or not value["files"] or len(value["files"]) > MAX_FILES):
        raise Refused("expected manifest rejected")
    paths = set()
    for name, digest in value["files"].items():
        parsed = PurePosixPath(name) if isinstance(name, str) else None
        if (parsed is None or not parsed.is_absolute() or name.startswith("//") or len(parsed.parts) < 2 or ".." in parsed.parts
                or str(parsed) != name or not _digest(digest)):
            raise Refused("expected file list rejected")
        paths.add(name)
    if len(paths) != len(value["files"]):
        raise Refused("duplicate expected file")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, required=True)
    parser.add_argument("--password-file", type=Path, required=True)
    parser.add_argument("--expected", type=Path, required=True, help="authenticated private schema-1 expected manifest")
    parser.add_argument("--output", type=Path, required=True, help="new private restore directory")
    args = parser.parse_args(argv)
    interrupted_flag = False

    def on_signal(_signum, _frame):
        nonlocal interrupted_flag
        interrupted_flag = True

    signals = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    previous = {signum: signal.signal(signum, on_signal) for signum in signals}
    try:
        expected = _expected_file(args.expected)
        result = readback(args.repository, args.password_file, expected, args.output,
                          interrupted=lambda: interrupted_flag)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError, InterruptedError, TimeoutError):
        raise SystemExit("Local repository readback failed") from None
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
