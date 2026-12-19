#!/usr/bin/env python3
"""Write a private manifest of regular files included in a terrace backup."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

MAX_BYTES = 1024 * 1024 - 512  # Reserve room for the reader's fixed snapshot envelope.


def signature(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("not a single regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def file_digest(directory, name):
    def observed():
        return signature(os.stat(name, dir_fd=directory, follow_symlinks=False))

    expected = observed()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        if signature(os.fstat(stream.fileno())) != expected:
            raise ValueError("backup input changed before hashing")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if signature(os.fstat(stream.fileno())) != expected or observed() != expected:
            raise ValueError("backup input changed while hashing")
    return digest


def walk_error(_error):
    raise ValueError("unreadable backup input subtree")


def manifest(roots, excludes):
    result = {}
    checked = []
    for root in map(Path, roots):
        if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("invalid backup input root")
        if any(root == old or old in root.parents or root in old.parents for old in checked):
            raise ValueError("overlapping backup input roots")
        checked.append(root)
        excluded = set(excludes.get(str(root), ()))
        for base, dirs, files, directory in os.fwalk(root, follow_symlinks=False, onerror=walk_error):
            for name in dirs:
                if not stat.S_ISDIR(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                    raise ValueError("invalid directory in backup input")
            for name in files:
                if Path(base) == root and name in excluded:
                    continue
                result[str(Path(base) / name)] = file_digest(directory, name)
    if not result:
        raise ValueError("empty backup input")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--root", action="append", required=True)
    parser.add_argument("--exclude", action="append", default=[], metavar="ROOT:NAME")
    args = parser.parse_args()
    excludes = {}
    for item in args.exclude:
        root, sep, name = item.rpartition(":")
        if not sep or not name or "/" in name:
            raise ValueError("invalid exclusion")
        excludes.setdefault(root, []).append(name)
    data = json.dumps(manifest(args.root, excludes), sort_keys=True, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_BYTES:
        raise ValueError("manifest exceeds size limit")
    out = Path(args.output)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        dfd = os.open(out.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        try:
            out.unlink()
        except OSError:
            pass
        raise


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"terrace backup rehearsal manifest failed: {exc.__class__.__name__}", file=sys.stderr)
        raise SystemExit(1)
