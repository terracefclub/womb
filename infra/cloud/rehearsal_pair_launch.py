"""Build the Mac-side approved plan for one synthetic off-site pair rehearsal."""

import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time

import rehearsal_lease as lease
import rehearsal_pair_observer as observer
import rehearsal_pair_install as install
import rehearsal_pair_operations as operations
import rehearsal_pair_storage_lease as storage
import rehearsal_pair_writer as writer
import rehearsal_production_pair as pair


PROVIDER_VERSION = "1.42.0"
PAIR_LIFETIME = 20095
STORAGE_LIFETIME = 21595
PAIR_LOCATION = "nbg1"
STORAGE_LOCATION = "hel1"
STORAGE_TYPE = "cpx22"
APP_TYPE = "cpx42"
RELAY_TYPE = "cpx22"
KEY_NAMES = ("approver", "reader-app", "reader-relay")


def _private_file(path, limit):
    path = Path(path)
    pair.require(path.is_absolute() and path.parent == path.parent.resolve()
                 and path.name in (*KEY_NAMES, *(name + ".pub" for name in KEY_NAMES),
                                   "app.password", "relay.password"),
                 "operator credential path rejected")
    data = lease.read_private(path, limit)
    return path, data


def _derived_public(private, expected, ssh_keygen):
    try:
        result = subprocess.run(
            [ssh_keygen, "-y", "-f", str(private)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"PATH": str(Path(ssh_keygen).parent), "HOME": str(private.parent), "LC_ALL": "C"},
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise pair.Refused("operator key pair verification failed") from None
    try:
        derived = writer.approval_key(result.stdout.decode("ascii", "strict").strip())
    except (UnicodeDecodeError, pair.Refused):
        raise pair.Refused("operator key pair verification failed") from None
    pair.require(result.returncode == 0 and derived == expected, "operator key pair verification failed")


def remote_credential(value):
    # Linux checks symlinks on the builder. Resolving /home on macOS can map it to /System/Volumes/Data.
    if not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        return False
    path = PurePosixPath(value)
    return path.root == "/" and str(path) == value and ".." not in path.parts and path.name == "provider-token"


def operator(root, ready, token, inventory, builder_cidr, reader_cidr, *, now=time.time, resolver):
    """Validate private Mac material and build a fixed, independent operator plan.

    `resolver` is an already-created observer.ReadOnly bound to `token`. The function
    only validates its binding; it makes no provider requests and returns the
    `observer.MacOperator` that performs the approved workflow when dispatched.
    """
    root = lease.private_directory(Path(root))
    pair.require(root == root.resolve() and type(ready) is dict and set(ready) == {
        "prepared", "warm", "inputs", "pair_key", "storage_key", "prewarm_key", "nonce"},
        "prepared launch authority rejected")
    pair.require(type(token) is bytes and token == token.strip()
                 and re.fullmatch(rb"[A-Za-z0-9_-]{16,256}", token) is not None,
                 "provider credential rejected")
    pair.require(type(resolver) is observer.ReadOnly and resolver.token == token.decode("ascii"),
                 "read-only resolver binding rejected")
    pair.require(type(inventory) is dict and set(inventory) == set(lease.INVENTORY),
                 "baseline inventory shape rejected")

    warm, inputs = ready["warm"], ready["inputs"]
    pair.require(type(warm) is dict and type(inputs) is dict
                 and pair.is_digest(ready["prepared"])
                 and pair.is_digest(ready["nonce"])
                 and re.fullmatch(r"[0-9a-f]{32}", warm.get("run", ""))
                 and re.fullmatch(r"[0-9a-f]{32}", warm.get("storageRun", ""))
                 and warm["run"] != warm["storageRun"]
                 and warm.get("mode") == "prewarm" and warm.get("launchable") is False
                 and pair.is_digest(warm.get("inputsSha256"))
                 and pair.is_digest(warm.get("sourceSha256"))
                 and pair.is_digest(warm.get("creatorSha256"))
                 and pair.is_digest(warm.get("hostKeySha256"))
                 and pair.is_digest(inputs.get("source_sha256"))
                 and hashlib.sha256((json.dumps(inputs, indent=2, sort_keys=True) + "\n").encode("utf-8")).hexdigest()
                     == warm["inputsSha256"]
                 and inputs.get("source_sha256") == warm["sourceSha256"]
                 and inputs.get("storage_run") == warm["storageRun"]
                 and remote_credential(inputs.get("credential_file")),
                 "prewarm launch inputs rejected")

    # The prewarm receipt binds its normalized host key to the exact approved pin bytes.
    prewarm_key = writer.approval_key(ready["prewarm_key"])
    pair.require(install.public_key((prewarm_key + "\n").encode("ascii")) == warm["hostKeyFingerprint"]
                 and hashlib.sha256((prewarm_key + "\n").encode("ascii")).hexdigest() == warm["hostKeySha256"],
                 "prewarm host pin binding rejected")

    pair_run, storage_run = warm["run"], warm["storageRun"]
    lease.expected_names(pair_run)
    lease.expected_names(storage_run)
    pair_key = writer.approval_key(ready["pair_key"])
    storage_key = writer.approval_key(ready["storage_key"])
    pair.require(install.public_key((pair_key + "\n").encode("ascii")) == warm.get("stockOperatorFingerprint")
                 and pair_key != storage_key,
                 "prepared bootstrap identity binding rejected")

    paths = {name: root / name for name in (
        "approver", "approver.pub", "reader-app", "reader-app.pub", "reader-relay", "reader-relay.pub",
        "app.password", "relay.password",
    )}
    contents = {name: _private_file(path, 16384 if name in KEY_NAMES else 4096)[1]
                for name, path in paths.items()}
    publics = {
        "approver": writer.approval_key(contents["approver.pub"].decode("ascii").strip()),
        "app": writer.approval_key(contents["reader-app.pub"].decode("ascii").strip()),
        "relay": writer.approval_key(contents["reader-relay.pub"].decode("ascii").strip()),
    }
    pair.require(len(set(publics.values())) == 3
                 and pair_key not in publics.values() and storage_key not in publics.values(),
                 "operator identities must be distinct")
    for name, public in (("approver", publics["approver"]), ("reader-app", publics["app"]),
                         ("reader-relay", publics["relay"])):
        _derived_public(paths[name], public, shutil.which("ssh-keygen") or "")
    app_password, relay_password = contents["app.password"], contents["relay.password"]
    pair.require(re.fullmatch(rb"[0-9a-f]{64}\n", app_password) is not None
                 and re.fullmatch(rb"[0-9a-f]{64}\n", relay_password) is not None
                 and app_password != relay_password,
                 "role repository credentials must be separate")

    pair.require(type(builder_cidr) is str and type(reader_cidr) is str,
                 "builder and independent reader addresses rejected")
    placement = operations.Placement(builder_cidr, PAIR_LOCATION, APP_TYPE, RELAY_TYPE)
    placement.validate()
    # StoragePlan applies its own canonical public /32 checks to both addresses.
    stamp = now()
    pair.require(type(stamp) in (int, float) and math.isfinite(stamp) and stamp >= 0,
                 "launch clock rejected")
    whole_seconds = int(stamp)
    baseline = lease.baseline_from(inventory)
    baseline_sha256 = pair.digest(baseline)
    credential_sha256 = hashlib.sha256(token).hexdigest()
    plan = storage.StoragePlan(
        run=storage_run,
        pair_run=pair_run,
        pair_location=PAIR_LOCATION,
        location=STORAGE_LOCATION,
        server_type=STORAGE_TYPE,
        builder_cidr=builder_cidr,
        reader_cidr=reader_cidr,
        baseline_sha256=baseline_sha256,
        creator_sha256=warm["creatorSha256"],
        adapter_sha256=warm["sourceSha256"],
        operator_public_key=storage_key,
        nonce_sha256=ready["nonce"],
        pair_expires_at=whole_seconds + PAIR_LIFETIME,
        expires_at=whole_seconds + STORAGE_LIFETIME,
    )
    plan.check()
    plan.check_window(whole_seconds, starting=True)
    local = observer.MacOperator(
        root,
        inputs,
        warm,
        plan,
        placement,
        baseline,
        resolver=resolver,
        pair_key=pair_key,
        approver=publics["approver"],
        reader_keys={"app": paths["reader-app"], "relay": paths["reader-relay"]},
        passwords={"app": paths["app.password"], "relay": paths["relay.password"]},
        credential_sha=credential_sha256,
        version=PROVIDER_VERSION,
    )
    return local
