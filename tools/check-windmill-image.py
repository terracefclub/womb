"""Verify the staged Windmill dockerTools archive without unpacking or executing it."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import zlib

BLOCK = 512
CHUNK = 1024 * 1024
MAX_ARCHIVE = 10 * 1024**3
MAX_TAR = 24 * 1024**3
MAX_LAYER = 8 * 1024**3
MAX_ELF = 1024**3
MAX_JSON = 8 * CHUNK
MAX_METADATA = 64 * 1024
MAX_MEMBERS = 300_000
MAX_PATH_BYTES = 96 * CHUNK
MAX_LAYERS = 125
SHA = r"[0-9a-f]{64}"
STORE_OBJECT = r"[0-9abcdfghijklmnpqrsvwxyz]{32}-[a-zA-Z0-9+._?=-]+"
STORE = r"/nix/store/" + STORE_OBJECT
LABEL = "org.opencontainers.image."


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class Stream:
    """Bound and optionally hash reads, also constraining nested member readers."""

    def __init__(self, source, limit, hashed=False, member=False):
        self.source, self.limit, self.member = source, limit, member
        self.count = 0
        self.digest = hashlib.sha256() if hashed else None

    def read(self, size):
        require(0 <= size <= MAX_JSON, "invalid stream read")
        remaining = self.limit - self.count
        data = self.source.read(min(size, remaining) if self.member else min(size, remaining + 1))
        self.count += len(data)
        require(self.count <= self.limit, "stream size limit exceeded")
        if self.digest is not None:
            self.digest.update(data)
        return data


def exact(stream, size):
    data = stream.read(size)
    require(len(data) == size, "truncated archive")
    return data


def drain(stream):
    while stream.read(CHUNK):
        pass


def unique_items(items):
    result = {}
    for key, value in items:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def json_bytes(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_items)


def pax_fields(data):
    fields, offset = {}, 0
    while offset < len(data):
        space = data.find(b" ", offset, offset + 8)
        require(space > offset and data[offset:space].isdigit(), "invalid PAX record")
        end = offset + int(data[offset:space])
        require(space + 1 < end <= len(data) and data[end - 1:end] == b"\n", "invalid PAX record size")
        key, separator, value = data[space + 1:end - 1].partition(b"=")
        # Nix emits path/linkpath extensions for names beyond the normal tar fields.
        require(separator and key in (b"path", b"linkpath") and key not in fields,
                "unsupported PAX attribute")
        fields[key] = value.decode("utf-8")
        offset = end
    require(fields, "empty PAX extension")
    return fields


def tar_entries(stream, maximum):
    """Read standard tar headers and the bounded extensions used by dockerTools."""
    fields = {}
    for _ in range(maximum + 1):
        header = exact(stream, BLOCK)
        if not any(header):
            require(not fields and not any(exact(stream, BLOCK)), "invalid archive terminator")
            padding = 0
            while data := stream.read(CHUNK):
                padding += len(data)
                require(padding <= CHUNK and not any(data), "data after archive terminator")
            require(padding % BLOCK == 0, "misaligned archive padding")
            return
        info = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
        require(0 <= info.size <= MAX_LAYER, "invalid tar member size")
        if info.type in (tarfile.XHDTYPE, tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
            require(0 < info.size <= MAX_METADATA and len(fields) < 2, "oversized or excessive tar extension")
            content = exact(stream, info.size)
            if info.type == tarfile.XHDTYPE:
                extension = pax_fields(content)
            else:
                require(content.endswith(b"\0") and b"\0" not in content[:-1], "invalid GNU name extension")
                key = b"path" if info.type == tarfile.GNUTYPE_LONGNAME else b"linkpath"
                extension = {key: content[:-1].decode("utf-8")}
            require(not fields.keys() & extension.keys(), "duplicate tar extension attribute")
            fields.update(extension)
        else:
            require(info.type in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE),
                    "unsupported tar member type")
            require(info.isreg() or info.size == 0, "unexpected tar member payload")
            if b"path" in fields:
                info.name = fields[b"path"]
            if b"linkpath" in fields:
                require(info.issym(), "link extension on non-symlink")
                info.linkname = fields[b"linkpath"]
            fields = {}
            payload = Stream(stream, info.size, member=True)
            yield info, payload
            require(payload.count == info.size, "member payload was not fully verified")
        require(not any(exact(stream, -info.size % BLOCK)), "nonzero member padding")
    raise ValueError("archive member limit exceeded")


def canonical(name, directory=False, inner=False):
    require(isinstance(name, str) and len(name.encode("utf-8")) <= 4096
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            and "\\" not in name, "invalid archive path")
    if inner and name.startswith("/"):
        name = name[1:]
        require(name in ("nix", "nix/store") or name.startswith("nix/store/"),
                "unexpected absolute layer path")
    if name.startswith("./"):
        name = name[2:]
    if directory:
        name = name.removesuffix("/")
        if name in ("", "."):
            return ""
    parts = name.split("/")
    require(0 < len(parts) <= 64 and all(p and p not in (".", "..") and not p.startswith(".wh.")
                                       for p in parts), "unsafe path or whiteout")
    return name


def layer_inventory(layer, entries, implicit_dirs, path_bytes, targets, found):
    for info, payload in tar_entries(layer, MAX_MEMBERS):
        path = canonical(info.name, info.isdir(), inner=True)
        if info.issym():
            require(0 < len(info.linkname.encode("utf-8")) <= 4096
                    and not any(ord(ch) < 32 or ord(ch) == 127 for ch in info.linkname),
                    "invalid symlink target")
        parts = path.split("/")
        parents = ["/".join(parts[:i]) for i in range(1, len(parts))]
        require(all(parent not in entries or entries[parent][0] for parent in parents),
                "member hidden behind a non-directory ancestor")
        new_parents = set(parents) - implicit_dirs
        implicit_dirs.update(new_parents)
        path_bytes += sum(len(parent.encode("utf-8")) for parent in new_parents)
        identity = (info.isdir(), info.mode, info.uid, info.gid)
        if path in entries:
            require(info.isdir() and path in ("nix", "nix/store")
                    and entries[path] == identity, "layer overwrites an existing path")
        else:
            path_bytes += len(path.encode("utf-8"))
            require(len(entries) < MAX_MEMBERS and len(implicit_dirs) < MAX_MEMBERS,
                    "combined layer member limit exceeded")
            require(info.isdir() or path not in implicit_dirs, "layer replaces an existing ancestor")
            entries[path] = identity
        require(path_bytes <= MAX_PATH_BYTES, "combined layer path budget exceeded")
        if path in targets:
            require(info.isreg() and path not in found and 0 < info.size <= MAX_ELF
                    and info.mode & 0o7555 == 0o555, "invalid Windmill image executable")
            state = hashlib.sha256()
            while data := payload.read(CHUNK):
                state.update(data)
            require(state.hexdigest() == targets[path], "Windmill executable digest mismatch")
            found.add(path)
        else:
            drain(payload)
    return path_bytes


def bounded_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    binary = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, "invalid input file size")
        return binary, info
    except BaseException:
        binary.close()
        raise


def check_config(config, app, version, revision, digests):
    require((config["os"], config["architecture"]) == ("linux", "amd64"), "unexpected image platform")
    require(config["rootfs"] == {"type": "layers", "diff_ids": digests}, "image layer order or digest mismatch")
    settings = config["config"]
    require(set(settings) == {"Cmd", "WorkingDir", "User", "Env", "Labels", "ExposedPorts"}
            and settings["Cmd"] == [f"{app}/bin/windmill"]
            and settings["WorkingDir"] == "/usr/src/app"
            and settings["User"] == "44123:44123"
            and settings["ExposedPorts"] == {"8000/tcp": {}}, "unexpected Windmill runtime configuration")
    require(settings["Labels"] == {
        LABEL + "source": "https://github.com/windmill-labs/windmill",
        LABEL + "version": version,
        LABEL + "revision": revision,
    }, "unexpected Windmill release labels")
    env = unique_items(entry.split("=", 1) for entry in settings["Env"])
    require(set(env) == {"PATH", "HOME", "TZ", "TZDIR", "SSL_CERT_FILE"}
            and env["HOME"] == "/tmp" and env["TZ"] == "Etc/UTC"
            and all(re.fullmatch(STORE + "/bin", path) for path in env["PATH"].split(":"))
            and re.fullmatch(STORE + "/share/zoneinfo", env["TZDIR"])
            and re.fullmatch(STORE + "/etc/ssl/certs/ca-bundle.crt", env["SSL_CERT_FILE"]),
            "unexpected Windmill image environment")


def runtime_paths(root, app, libc):
    require(re.fullmatch(STORE, root), "invalid inventory root")
    result = subprocess.run(["nix", "path-info", "--offline", "--recursive", root],
                            check=True, timeout=60, capture_output=True, text=True)
    paths = result.stdout.splitlines()
    require(0 < len(paths) <= MAX_MEMBERS and len(paths) == len(set(paths))
            and root in paths and app in paths and all(re.fullmatch(STORE, p) for p in paths),
            "invalid runtime closure")
    runtime = set(paths) - {root}
    require(re.fullmatch(STORE, libc) and Path(libc).name.endswith("-glibc-2.44-79")
            and {p for p in runtime if Path(p).name.split("-", 1)[1].startswith("glibc-")} == {libc},
            "missing patched libc or unexpected second libc")
    names = [Path(p).name.split("-", 1)[1] for p in runtime]
    require([p for p in names if p.startswith("openssl-")] == ["openssl-3.5.10"]
            and not any(p.startswith(("libssh2-", "krb5-")) for p in names),
            "unexpected TLS or transfer dependencies")
    return runtime


def verify_runtime(entries, expected):
    actual = {"/nix/store/" + path.split("/", 3)[2]
              for path in entries if path.startswith("nix/store/")}
    require(expected and actual == expected, "image and realized runtime paths disagree")
    require(not any((path == "bin/sqlite3" or path.endswith("/bin/sqlite3")) for path in entries),
            "unexpected SQLite shell in runtime")
    payload = "".join(p + "\n" for p in sorted(actual))
    return {"runtimePaths": len(actual), "runtimePathsSha256": hashlib.sha256(payload.encode()).hexdigest()}


def verify_archive(path, app, version, revision, targets, runtime=None):
    binary, before = bounded_file(path, MAX_ARCHIVE)
    with binary:
        raw = Stream(binary, before.st_size, hashed=True)
        data = Stream(gzip.GzipFile(fileobj=raw) if binary.peek(2)[:2] == b"\x1f\x8b" else raw, MAX_TAR)
        config = config_name = manifest = None
        paths, digests, entries, implicit_dirs, found = [], [], {}, set(), set()
        path_bytes = 0
        for info, payload in tar_entries(data, MAX_LAYERS + 2):
            name = canonical(info.name)
            require(info.isreg() and manifest is None, "unexpected outer archive member")
            if re.fullmatch(SHA + "/layer.tar", name):
                require(config is None and len(paths) < MAX_LAYERS and name not in paths,
                        "misplaced or repeated image layer")
                layer = Stream(payload, info.size, hashed=True, member=True)
                path_bytes = layer_inventory(layer, entries, implicit_dirs, path_bytes, targets, found)
                digest = layer.digest.hexdigest()
                require(digest == name.split("/", 1)[0], "image layer digest mismatch")
                paths.append(name)
                digests.append("sha256:" + digest)
            elif re.fullmatch(SHA + r"\.json", name):
                require(config is None and paths and 0 < info.size <= MAX_JSON, "invalid image config")
                content = exact(payload, info.size)
                require(hashlib.sha256(content).hexdigest() + ".json" == name, "image config digest mismatch")
                config, config_name = json_bytes(content), name
            elif name == "manifest.json":
                require(config is not None and 0 < info.size <= MAX_JSON, "invalid Docker manifest")
                manifest = json_bytes(exact(payload, info.size))
            else:
                raise ValueError("unexpected outer archive member")

        require(manifest == [{"Config": config_name, "RepoTags": [f"terrace/windmill:{version}"],
                              "Layers": paths}], "unexpected release tag or manifest")
        check_config(config, app, version, revision, digests)
        require(found == targets.keys(), "missing audited Windmill executable")
        for path in (*targets, "usr/src/app/."):
            parts = path.split("/")
            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])
                require(parent in entries and entries[parent][0] and entries[parent][1] & 0o111 == 0o111,
                        "image executable ancestor is inaccessible")
        if "" in entries:
            require(entries[""][0] and entries[""][1] & 0o111 == 0o111, "image root is inaccessible")
        after = os.fstat(binary.fileno())
        require(raw.count == before.st_size and (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns), "archive changed during verification")
        inventory = verify_runtime(entries, runtime) if runtime is not None else {}
        return {**inventory, "tag": f"terrace/windmill:{version}", "revision": revision,
                "archiveSha256": raw.digest.hexdigest(), "configDigest": "sha256:" + config_name[:-5],
                "diffIds": digests, "elfSha256": targets[f"{app[1:]}/bin/.windmill-wrapped"],
                "wrapperSha256": targets[f"{app[1:]}/bin/windmill"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("archive", "compiled-audit"):
        parser.add_argument("--" + option, type=Path, required=True)
    for option in ("app", "version", "revision"):
        parser.add_argument("--" + option, required=True)
    args = parser.parse_args()
    try:
        require(re.fullmatch(STORE, args.app) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", args.version)
                and re.fullmatch(r"[0-9a-f]{40}", args.revision), "invalid expected release")
        recipe = Path(__file__).resolve().parents[1] / "platform/windmill/source"
        result = subprocess.run([
            "nix", "eval", "--offline", "--impure", "--builders", "", "--max-jobs", "1",
            "--option", "post-build-hook", "", "--json", "--file", recipe, "--apply",
            "r: { inherit (r) version rev; image = r.image.outPath; app = r.app.outPath; runtime = r.runtimeRoot.outPath; "
            "libc = r.libc.outPath; }",
        ], check=True, timeout=60, capture_output=True)
        pin = json.loads(result.stdout)
        root = pin.pop("runtime")
        libc = pin.pop("libc")
        require(pin == {"version": args.version, "rev": args.revision, "app": args.app,
                        "image": str(args.archive)}, "expected the pinned Nix image and app")
        audit_file, info = bounded_file(args.compiled_audit, MAX_JSON)
        with audit_file:
            audit_bytes = exact(audit_file, info.st_size)
            require(not audit_file.read(1), "compiled audit receipt changed during read")
            audit = json_bytes(audit_bytes)
        elf_hash = audit["elfSha256"]
        require(audit["app"] == args.app and audit["blocked"] is False and audit["revision"] == args.revision
                and audit["version"] == "v" + args.version and re.fullmatch(SHA, elf_hash),
                "compiled release receipt is blocked or mismatched")
        local, _ = bounded_file(f"{args.app}/bin/windmill", CHUNK)
        with local:
            wrapper_hash = hashlib.file_digest(local, "sha256").hexdigest()
        targets = {f"{args.app[1:]}/bin/{name}": digest for name, digest in
                   (("windmill", wrapper_hash), (".windmill-wrapped", elf_hash))}
        receipt = verify_archive(args.archive, args.app, args.version, args.revision, targets,
                                 runtime=runtime_paths(root, args.app, libc))
        receipt["libc"] = libc
        receipt["compiledAuditSha256"] = hashlib.sha256(audit_bytes).hexdigest()
        print(json.dumps(receipt, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
            EOFError, OverflowError, RecursionError, tarfile.TarError, zlib.error, subprocess.SubprocessError):
        print("Windmill image verification failed; archive content and paths suppressed.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
