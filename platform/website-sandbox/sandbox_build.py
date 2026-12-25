"""Build a pull request's sandbox system from its CI archives.

Shared by tools/website-sandbox and by the sandbox host, which composes every
CI upload itself (terrace_sandbox.py). The archives are data: nothing in them
runs here, and what a sandbox contains is decided by this repository alone.
"""
import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

# Unpacked size of one release archive; today's are well under a tenth of it.
UNPACKED = 6 * 1024**3


class Failure(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def run(*command, timeout=3600, **options):
    result = subprocess.run([str(part) for part in command], stdout=subprocess.PIPE, text=True, timeout=timeout, **options)
    if result.returncode:
        raise Failure(f"{Path(str(command[0])).name} exited with status {result.returncode}.", result.returncode)
    return result.stdout


def nix_build(platform, file, **arguments):
    pairs = [part for name, value in arguments.items() for part in ("--argstr", name, str(value))]
    # getFlake reads this checkout, so evaluation starts in it.
    return run("nix", "--extra-experimental-features", "nix-command flakes", "build", "--impure", "--no-link", "--print-out-paths",
               "--no-write-lock-file", "--file", file, *pairs, cwd=platform).strip()


def manifest(archive, component):
    """The archive's own release manifest, read without extracting anything."""
    value, unpacked = None, 0
    try:
        with tarfile.open(archive, "r|gz") as bundle:
            for member in bundle:
                unpacked += member.size
                if unpacked > UNPACKED:
                    raise Failure(f"The {component} archive unpacks to more than {UNPACKED // 1024**3} GiB.")
                if value is None and member.name.removeprefix("./") == "release.json" and member.isfile() and member.size < 64 * 1024 * 1024:
                    value = json.load(bundle.extractfile(member))
    except (tarfile.TarError, EOFError, OSError, ValueError):
        value = None
    if not isinstance(value, dict) or value.get("component") != component or not re.fullmatch(r"[0-9a-f]{40}", str(value.get("revision"))) \
            or not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){2}", str((value.get("runtime") or {}).get("node"))):
        raise Failure(f"{Path(archive).name} is not a {component} release archive.")
    return value


def digest(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def compute_pin(web, cms):
    identities = {(value["revision"], value["runtime"]["node"]) for value in (manifest(web, "web"), manifest(cms, "cms"))}
    if len(identities) != 1:
        raise Failure("The two archives come from different builds.")
    revision, node = identities.pop()
    # Unknown migrations: a sandbox always starts from an empty database.
    return {"revision": revision, "node": node, "migrations": None, "web": digest(web), "cms": digest(cms)}


def system(platform, pull_request, web, cms, source, private_ca, domain, pin=None, **options):
    return nix_build(platform, "website-sandbox.nix", webArchive=web, cmsArchive=cms, tfcSource=source, pullRequest=pull_request,
                     pin=json.dumps(pin or compute_pin(web, cms)), privateCA=json.dumps(private_ca), sandboxDomain=domain, **options)
