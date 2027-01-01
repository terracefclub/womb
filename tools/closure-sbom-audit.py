#!/usr/bin/env python3
"""Scan an already realized Nix closure and an optional pinned Docker archive."""
import argparse
from copy import deepcopy
from contextlib import nullcontext
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import stat
import time
import subprocess
import sys
import tempfile
import urllib.parse
import zlib

CHUNK = 1024 * 1024
MAX_JSON = 128 * CHUNK
MAX_DB = 4 * 1024**3
MAX_ARCHIVE = 10 * 1024**3
MAX_EXPANDED = 24 * 1024**3
LEVELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "NEGLIGIBLE", "UNKNOWN")
SHA256 = re.compile(r"[0-9a-f]{64}")
HERE = Path(__file__).resolve().parent
STAGE = "input validation"


def require(condition):
    if not condition:
        raise ValueError()


def read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    stream = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit)
        return stream, info
    except BaseException:
        stream.close()
        raise


def decode(data):
    def unique(items):
        result = {}
        for key, value in items:
            require(key not in result)
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError()

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid_constant)


def read_json(path):
    stream, info = read_regular(path, MAX_JSON)
    with stream:
        data = stream.read(MAX_JSON + 1)
    require(len(data) == info.st_size)
    return decode(data), hashlib.sha256(data).hexdigest()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stage_file(path, dest, expected, limit, decompress=False):
    require(SHA256.fullmatch(expected))
    src, info = read_regular(path, limit)
    with src:
        require(hashlib.file_digest(src, "sha256").hexdigest() == expected)
        src.seek(0)
        state = hashlib.sha256()
        written = 0
        decoder = gzip.GzipFile(fileobj=src) if decompress and src.peek(2).startswith(b"\x1f\x8b") else src
        try:
            with dest.open("xb") as output:
                while data := decoder.read(CHUNK):
                    check_cancelled()
                    written += len(data)
                    require(written <= (MAX_EXPANDED if decompress else limit))
                    state.update(data)
                    output.write(data)
        finally:
            if decoder is not src:
                decoder.close()
        require(written > 0 and file_identity(os.fstat(src.fileno())) == file_identity(info))
        if decoder is src:
            require(state.hexdigest() == expected)
    return state.hexdigest()


def signal_owned_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


CANCELLED = False


def cancel(_signum, _frame):
    global CANCELLED
    CANCELLED = True


def check_cancelled():
    if CANCELLED:
        raise InterruptedError()


def run(command, env, work, output=None, timeout=180):
    check_cancelled()
    deadline = time.monotonic() + timeout
    with (output.open("xb") if output is not None else nullcontext(subprocess.DEVNULL)) as stream:
        child = subprocess.Popen(command, env=env, cwd=work, start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.DEVNULL)
        try:
            while True:
                check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    code = child.wait(timeout=min(0.5, remaining))
                except subprocess.TimeoutExpired:
                    continue
                if code:
                    raise subprocess.CalledProcessError(code, command)
                return
        finally:
            signal_owned_group(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            signal_owned_group(child.pid, signal.SIGKILL)
            child.wait()


def scanner_environment(tools, work):
    for folder in ("home", "config", "cache", "tmp", "db"):
        (work / folder).mkdir(mode=0o700)
    return {
        "PATH": str(tools / "bin") + ":" + os.defpath,
        "HOME": str(work / "home"),
        "XDG_CONFIG_HOME": str(work / "config"),
        "XDG_CACHE_HOME": str(work / "cache"),
        "TMPDIR": str(work / "tmp"),
        "NIX_CONFIG": "experimental-features = nix-command\nsubstituters =\n",
        "GRYPE_CHECK_FOR_APP_UPDATE": "false",
        "GRYPE_DB_AUTO_UPDATE": "false",
        "GRYPE_DB_VALIDATE_AGE": "true",
        "GRYPE_DB_CACHE_DIR": str(work / "db"),
        "GRYPE_EXTERNAL_SOURCES_ENABLE": "false",
        "SYFT_CHECK_FOR_APP_UPDATE": "false",
        "SYFT_JAVA_USE_NETWORK": "false",
    }


def import_database(args, tools, env, work):
    """Import the pinned database, once per --db-dir when several audits share one."""
    cache = getattr(args, "db_dir", None)
    suffix = "grype-db.tar.zst" if args.db_archive.name.endswith(".zst") else "grype-db.tar.gz"
    db = work / suffix
    stage_file(args.db_archive, db, args.db_sha256, MAX_DB)
    if cache is not None:
        cache = cache.absolute()
        cache.mkdir(mode=0o700, exist_ok=True)
        env["GRYPE_DB_CACHE_DIR"] = str(cache / "db")
        marker = cache / "imported.sha256"
        if marker.is_file() and marker.read_text() == args.db_sha256:
            db.unlink()
            return
        marker.unlink(missing_ok=True)
    run([tools / "bin/grype", "db", "import", db], env, work, timeout=300)
    db.unlink()
    if cache is not None:
        marker.write_text(args.db_sha256)


def closure_evidence(tools, root, helpers, work, env, label):
    output = work / f"closure-{label}.json"
    run([tools / "bin/nix", "path-info", "--offline", "--recursive", "--json", root],
        env, work, output)
    records, _ = read_json(output)
    return inventory_evidence(root, records, helpers), set(records)


def inventory_evidence(root, records, helpers):
    report = helpers["inventory"](root, records)
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    return {"rootId": report["rootId"], "runtimePaths": report["uniquePaths"],
            "totalNarBytes": report["totalNarBytes"],
            "inventorySha256": hashlib.sha256(canonical).hexdigest()}


def sbom_components(report):
    require(isinstance(report, dict) and report.get("bomFormat") == "CycloneDX")
    packages = report.get("components")
    metadata = report.get("metadata", {})
    require(isinstance(packages, list) and packages and isinstance(metadata, dict))
    for component, is_metadata in ([(p, False) for p in packages]
                                   + ([(metadata["component"], True)] if "component" in metadata else [])):
        require(isinstance(component, dict) and isinstance(component.get("name"), str)
                and component["name"].strip())
        properties = component.get("properties", [])
        require(isinstance(properties, list))
        paths = set()
        for prop in properties:
            require(isinstance(prop, dict) and isinstance(prop.get("name"), str))
            if prop["name"] == "nix:output_path":
                paths.add(prop["value"])
        yield component, is_metadata, paths


def sbom_coverage(report, runtime_ids, identity):
    output_ids = {identity(path) for _, _, paths in sbom_components(report) for path in paths}
    require(runtime_ids and runtime_ids <= output_ids)
    return {"components": len(report["components"]), "coveredRuntimePaths": len(runtime_ids & output_ids),
            "additionalOutputPaths": len(output_ids - runtime_ids)}


def versioned_sbom(report, root_id, identity, allowed=frozenset()):
    """Require a version on every component; return the allowed names that had none.

    Grype silently matches nothing for a versionless package, so each such name
    must be stated by the caller.
    """
    skipped, unknown = set(), set()
    for component, is_metadata, paths in sbom_components(report):
        version = component.get("version", "")
        require(isinstance(version, str))
        if version.strip():
            continue
        if component["name"] in allowed:
            skipped.add(component["name"])
            continue
        path = next(iter(paths), "")
        if not (is_metadata and len(paths) == 1 and identity(path) == root_id
                and re.fullmatch(r"windmill-runtime-[0-9]+(?:\.[0-9]+)+", Path(path).name[33:])):
            unknown.add(component["name"])
    if unknown:
        print("Components without a version: " + ", ".join(sorted(unknown)), file=sys.stderr)
    require(not unknown)
    return sorted(skipped)


def rewrite_sbom(original, rewritten, old_root, new_root, old_paths, new_paths, identity, renamed=(),
                 allowed=frozenset()):
    def by_basename(paths):
        result = {}
        for path in paths:
            identity(path)
            result.setdefault(Path(path).name[33:], []).append(path)
        return result

    keys = ("name", "version", "purl", "cpe")
    previous, current = by_basename(old_paths), by_basename(new_paths)
    # A replaced dependency may carry a new version in its store name. Its
    # component keeps what the rewritten scan read, never the old metadata.
    updated = set()
    for old, new in renamed:
        require(old != new and new not in previous)
        if old in previous:
            previous[new] = previous.pop(old)
            updated.add(new)
    require({name: len(paths) for name, paths in previous.items()}
            == {name: len(paths) for name, paths in current.items()}
            and old_root != new_root and old_root in old_paths and new_root in new_paths
            and previous[Path(new_root).name[33:]] == [old_root])
    versioned_sbom(original, identity(old_root), identity, allowed)
    baseline = {}
    for component, _, paths in sbom_components(original):
        for path in paths & old_paths:
            require(path not in baseline)
            baseline[path] = component

    def original_of(name):
        # Outputs sharing a store name are told apart only by hash, which the
        # rewrite changes, so they must all have the same identity.
        first, *others = [baseline[path] for path in previous[name]]
        require(all(other.get(key) == first.get(key) for other in others for key in keys))
        return first

    # A synthetic root has no version of its own; a package root keeps its own.
    unmapped = set() if baseline.get(old_root, {}).get("version") else {new_root}
    enriched = deepcopy(rewritten)
    seen = set()
    for component, _, paths in sbom_components(enriched):
        runtime = paths & new_paths
        require(not (runtime & seen))
        seen.update(runtime)
        peers = [original_of(Path(path).name[33:]) for path in runtime
                 if path not in unmapped and Path(path).name[33:] not in updated | allowed]
        if not peers:
            continue
        version = component.get("version", "")
        require(isinstance(version, str) and (version == "" or version.strip()))
        for peer in peers:
            require(all(isinstance(peer.get(key), str) and peer[key].strip() for key in keys)
                    and peer["cpe"].startswith("cpe:2.3:"))
        if not version:
            peer = peers[0]
            require(paths == runtime and all(other.get(key) == peer.get(key) for other in peers for key in keys))
            require("cpe" not in component or component["cpe"] == peer["cpe"])
            require(component["name"] == Path(next(iter(runtime))).name[33:]
                    # sbomnix percent-encodes the purl, such as the + of k3s.
                    and urllib.parse.unquote(component.get("purl", "")) == "pkg:nix/" + component["name"])
            component.update({key: peer[key] for key in keys})
        else:
            for peer in peers:
                require(all(component.get(key) == peer.get(key) for key in keys))
    versioned_sbom(enriched, identity(new_root), identity, allowed)
    return enriched


def replay_rewrite(directory, closure, sbom, helpers):
    identity = helpers["identity"]
    rewrite = closure["rewrite"]
    old_root, root = rewrite["beforeRoot"], rewrite["rewrittenRoot"]
    records = {}
    documents = {}
    for label, expected_root in (("before-rewrite", old_root), ("rewritten", root)):
        records[label], raw_hash = read_json(directory / f"closure.{label}.paths.json")
        documents[label], sbom_hash = read_json(directory / f"closure.{label}.raw.cdx.json")
        require(raw_hash == checked_digest(rewrite[label]["pathsSha256"])
                and sbom_hash == checked_digest(rewrite[label]["rawSbomSha256"]))
        evidence = inventory_evidence(expected_root, records[label], helpers)
        require(evidence == rewrite[label]["inventory"])
        # Count exempt paths as the scan did, or the receipt cannot replay.
        exempt = {p for p in records[label] if Path(p).name[33:] in closure.get("unversioned", ())}
        counts = sbom_coverage(documents[label], {identity(p) for p in set(records[label]) - exempt}, identity)
        listed = {identity(out) for _, _, paths in sbom_components(sbom) for out in paths}
        counts["coveredRuntimePaths"] = len(records[label]) - len({p for p in exempt if identity(p) not in listed})
        if label == "rewritten":
            require(all(value == closure[key] for key, value in (evidence | counts).items()))
    expected = rewrite_sbom(documents["before-rewrite"], documents["rewritten"], old_root, root,
                            set(records["before-rewrite"]), set(records["rewritten"]), identity,
                            rewrite.get("renamed", ()),
                            frozenset(closure.get("unversioned", ())))
    require(expected == sbom and hashlib.sha256((json.dumps(expected, indent=2) + "\n").encode()).hexdigest()
            == closure["sbomSha256"])


def finding_index(report, archive=False):
    descriptor, source = report["descriptor"], report["source"]
    require(descriptor["name"] == "grype" and isinstance(descriptor["version"], str)
            and descriptor["version"].strip())
    require(isinstance(descriptor.get("db"), dict) and descriptor["db"])
    require(isinstance(source["type"], str) and source["type"].strip())
    require(source["type"] == ("image" if archive else "sbom-file"))
    require(report.get("ignoredMatches") in (None, []))
    matches = report["matches"]
    require(isinstance(matches, list))
    unique = {}
    for match in matches:
        vulnerability, artifact = match["vulnerability"], match["artifact"]
        key = vulnerability["id"], artifact["type"], artifact["name"], artifact["version"]
        severity = vulnerability["severity"]
        require(all(isinstance(p, str) and p.strip() for p in key) and isinstance(severity, str)
                and severity.upper() in LEVELS)
        severity = severity.upper()
        fix = vulnerability.get("fix", {})
        versions = fix.get("versions")
        if versions is None:
            versions = []
        require(isinstance(versions, list) and all(isinstance(v, str) and v.strip() for v in versions))
        previous, was_fixed = unique.get(key, (severity, False))
        unique[key] = min(previous, severity, key=LEVELS.index), was_fixed or bool(versions)

    return unique


def finding_totals(entries):
    counts = dict.fromkeys(LEVELS, 0)
    fixable = dict.fromkeys(LEVELS, 0)
    for severity, fixed in entries:
        counts[severity] += 1
        fixable[severity] += fixed
    return {"findings": counts, "fixable": fixable,
            "blocked": bool(counts["CRITICAL"] or counts["HIGH"])}


def findings(report, archive=False):
    return finding_totals(finding_index(report, archive).values())


def checked_digest(value):
    require(isinstance(value, str) and SHA256.fullmatch(value))
    return value


def comparable_database(database):
    require(isinstance(database, dict) and database)
    if "status" not in database:
        return database
    status = database["status"]
    require(isinstance(status, dict))
    if "valid" in status:
        require(status["valid"] is True)
    if "path" in status:
        path = status["path"]
        require(isinstance(path, str) and path.strip())
        if re.fullmatch(r"/(?:[^/\x00-\x1f\x7f]+/)*\.scan-[a-zA-Z0-9_-]+/db/6/vulnerability\.db", path):
            return {**database, "status": {**status, "path": None}}
    return database


def audited_findings(directory):
    require(not directory.is_symlink() and directory.is_dir())
    summary, _ = read_json(directory / "summary.json")
    common = {"schemaVersion", "databaseArchiveSha256", "databaseMetadataSha256",
              "toolsSha256", "blocked", "closure"}
    require(set(summary) in (common, common | {"archive"}))
    require(type(summary["schemaVersion"]) is int and summary["schemaVersion"] == 1)
    require(set(summary["toolsSha256"]) == {"nix", "sbomnix", "grype"})
    for value in summary["toolsSha256"].values():
        checked_digest(value)
    metadata_hash = checked_digest(summary["databaseMetadataSha256"])
    provenance = {"databaseArchiveSha256": checked_digest(summary["databaseArchiveSha256"]),
                  "toolsSha256": summary["toolsSha256"]}

    closure = summary["closure"]
    for key in ("rootId", "inventorySha256", "sbomSha256"):
        checked_digest(closure[key])
    for key in ("runtimePaths", "totalNarBytes", "components"):
        require(type(closure[key]) is int and closure[key] > 0)
    # Coverage counts were added to schema 1 after the first scan receipts.
    coverage = {"coveredRuntimePaths", "additionalOutputPaths"}
    if coverage & closure.keys():
        require(coverage <= closure.keys())
        exempt = closure.get("exemptRuntimePaths", 0)
        require(type(exempt) is int and (exempt == 0 or exempt > 0 and closure.get("unversioned")))
        require(type(closure["coveredRuntimePaths"]) is int
                and closure["coveredRuntimePaths"] + exempt == closure["runtimePaths"]
                and type(closure["additionalOutputPaths"]) is int and closure["additionalOutputPaths"] >= 0)
    sbom, sbom_hash = read_json(directory / "closure.cdx.json")
    require(sbom_hash == closure["sbomSha256"] and sbom["bomFormat"] == "CycloneDX"
            and isinstance(sbom["components"], list) and len(sbom["components"]) == closure["components"])

    helpers = runpy.run_path(str(HERE / "nix-runtime-closure"))
    versioned_sbom(sbom, closure["rootId"], helpers["identity"], frozenset(closure.get("unversioned", ())))
    if "rewrite" in closure:
        replay_rewrite(directory, closure, sbom, helpers)
    else:
        require(not any(os.path.lexists(directory / f"closure.{label}.{suffix}")
                        for label in ("before-rewrite", "rewritten")
                        for suffix in ("raw.cdx.json", "paths.json")))

    scopes = ("closure", "archive") if "archive" in summary else ("closure",)
    indexed, blocked, raw_database = {}, False, None
    for scope in scopes:
        evidence = summary[scope]
        if scope == "archive":
            for key in ("archiveSha256", "dockerTarSha256"):
                checked_digest(evidence[key])
        raw, report_hash = read_json(directory / (scope + ".grype.json"))
        require(report_hash == checked_digest(evidence["reportSha256"]))
        database = raw["descriptor"]["db"]
        metadata = json.dumps(database, sort_keys=True, separators=(",", ":")).encode()
        require(hashlib.sha256(metadata).hexdigest() == metadata_hash)
        require(raw_database is None or metadata == raw_database)
        raw_database = metadata
        index = finding_index(raw, archive=scope == "archive")
        totals = finding_totals(index.values())
        for key in ("findings", "fixable"):
            require(isinstance(evidence[key], dict) and all(type(n) is int for n in evidence[key].values())
                    and evidence[key] == totals[key])
        require(evidence["blocked"] is totals["blocked"])
        indexed[scope] = index
        blocked |= totals["blocked"]
    require(summary["blocked"] is blocked)
    provenance["database"] = json.dumps(comparable_database(database), sort_keys=True, separators=(",", ":"))
    return provenance, indexed, blocked


def public_keys(keys):
    # Never include scanner locations, PURLs, descriptions, or free-form values.
    rows = []
    for advisory, kind, name, version in sorted(keys):
        if (re.fullmatch(r"CVE-[0-9]{4}-[0-9]{4,12}|GHSA(?:-[a-z0-9]{4}){3}|RUSTSEC-[0-9]{4}-[0-9]{4}",
                         advisory)
                and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,31}", kind)
                and re.fullmatch(r"(?:@[a-zA-Z0-9_.-]{1,40}/)?[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,79}", name)
                and re.fullmatch(r"[0-9][a-zA-Z0-9.+:~_-]{0,63}", version)):
            rows.append({"advisory": advisory, "packageType": kind, "package": name, "version": version})
    return rows


def compare(old, new):
    before_context, before, _ = audited_findings(old)
    after_context, after, blocked = audited_findings(new)
    require(before_context == after_context and before.keys() == after.keys())
    result = {}
    for scope in before:
        previous, current = before[scope], after[scope]
        added = current.keys() - previous.keys()
        removed = previous.keys() - current.keys()
        present = previous.keys() & current.keys()
        result[scope] = {
            "added": {**finding_totals(current[key] for key in added), "identifiers": public_keys(added)},
            "removed": {**finding_totals(previous[key] for key in removed), "identifiers": public_keys(removed)},
            "stillPresent": {"old": finding_totals(previous[key] for key in present),
                             "new": finding_totals(current[key] for key in present),
                             "identifiers": public_keys(present)},
        }
    print(json.dumps({"blocked": blocked, "scopes": result}))
    return int(blocked)


def scan(args):
    global STAGE
    helpers = runpy.run_path(str(HERE / "nix-runtime-closure"))
    root, tools = args.closure, args.tools.resolve(strict=True)
    before_root = getattr(args, "before_rewrite_root", None)
    helpers["identity"](root)
    helpers["identity"](str(tools))
    require(os.path.lexists(root) and not root.endswith(".drv"))
    if before_root is not None:
        helpers["identity"](before_root)
        require(os.path.lexists(before_root) and not before_root.endswith(".drv") and before_root != root)
    tool_paths = {tool: (tools / "bin" / tool).resolve(strict=True) for tool in ("nix", "sbomnix", "grype")}
    for path in tool_paths.values():
        require(path.is_relative_to("/nix/store") and path.is_file() and os.access(path, os.X_OK))
    output = args.output.absolute()
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".scan-", dir=output) as private:
        work = Path(private)
        env = scanner_environment(tools, work)
        STAGE = "runtime closure inventory"
        closure, runtime_paths = closure_evidence(tools, root, helpers, work, env, "before")
        identity = helpers["identity"]
        extras = []
        if before_root is not None:
            baseline, baseline_paths = closure_evidence(tools, before_root, helpers, work, env, "original")
            rewrite = {"beforeRoot": before_root, "rewrittenRoot": root}
            renamed = getattr(args, "renamed", None) or []
            if renamed:
                rewrite["renamed"] = renamed
            for label, name, evidence in (("before-rewrite", "original", baseline),
                                          ("rewritten", "before", closure.copy())):
                path_report = work / f"closure.{label}.paths.json"
                (work / f"closure-{name}.json").rename(path_report)
                rewrite[label] = {"inventory": evidence, "pathsSha256": digest(path_report)}
                extras.append(path_report)

        STAGE = "offline vulnerability database import"
        import_database(args, tools, env, work)

        STAGE = "closure SBOM"
        sbom = work / "closure.cdx.json"
        run([tools / "bin/sbomnix", root, "--cdx", sbom], env, work, timeout=300)
        document, sbom_hash = read_json(sbom)
        allowed = frozenset(getattr(args, "unversioned", None) or ())
        exempt = {path for path in runtime_paths if Path(path).name[33:] in allowed}
        closure.update(sbom_coverage(document, {identity(path) for path in runtime_paths - exempt}, identity))
        if before_root is not None:
            rewritten_sbom = work / "closure.rewritten.raw.cdx.json"
            sbom.rename(rewritten_sbom)
            original_sbom = work / "closure.before-rewrite.raw.cdx.json"
            run([tools / "bin/sbomnix", before_root, "--cdx", original_sbom], env, work, timeout=300)
            original, original_hash = read_json(original_sbom)
            sbom_coverage(original, {identity(path) for path in baseline_paths
                                     if Path(path).name[33:] not in allowed}, identity)
            document = rewrite_sbom(original, document, before_root, root, baseline_paths, runtime_paths, identity,
                                    renamed, allowed)
            enriched = (json.dumps(document, indent=2) + "\n").encode()
            require(len(enriched) <= MAX_JSON)
            sbom.write_bytes(enriched)
            rewrite["rewritten"]["rawSbomSha256"] = sbom_hash
            rewrite["before-rewrite"]["rawSbomSha256"] = original_hash
            closure["rewrite"] = rewrite
            extras.extend((rewritten_sbom, original_sbom))
            sbom_hash = digest(sbom)
        skipped = versioned_sbom(document, closure["rootId"], identity, allowed)
        # An exempt path may still be in the SBOM; count only those it misses.
        missing = {path for path in exempt
                   if identity(path) not in {identity(out) for _, _, paths in sbom_components(document)
                                             for out in paths}}
        if missing:
            closure["exemptRuntimePaths"] = len(missing)
        closure["coveredRuntimePaths"] = closure["runtimePaths"] - len(missing)
        skipped = sorted({*skipped, *(Path(path).name[33:] for path in missing)})
        if skipped:
            closure["unversioned"] = skipped
        closure["sbomSha256"] = sbom_hash

        STAGE = "closure vulnerability scan"
        closure_report = work / "closure.grype.json"
        run([tools / "bin/grype", "sbom:" + str(sbom), "-o", "json"],
            env, work, closure_report, timeout=300)
        report, closure["reportSha256"] = read_json(closure_report)
        closure.update(findings(report))
        database_status = report["descriptor"]["db"]

        staged_outputs = [sbom, closure_report, *extras]
        database_metadata = json.dumps(database_status, sort_keys=True, separators=(",", ":")).encode()
        summary = {"schemaVersion": 1, "databaseArchiveSha256": args.db_sha256,
                   "databaseMetadataSha256": hashlib.sha256(database_metadata).hexdigest(),
                   "toolsSha256": {tool: digest(path) for tool, path in tool_paths.items()},
                   "closure": closure}
        if args.archive is not None:
            STAGE = "Docker archive digest verification"
            archive_path = work / "image.tar"
            tar_hash = stage_file(args.archive, archive_path, args.archive_sha256, MAX_ARCHIVE, decompress=True)
            STAGE = "Docker archive vulnerability scan"
            archive_report = work / "archive.grype.json"
            run([tools / "bin/grype", "docker-archive:" + str(archive_path), "-o", "json"],
                env, work, archive_report, timeout=600)
            report, report_hash = read_json(archive_report)
            require(report["descriptor"]["db"] == database_status)
            summary["archive"] = {**findings(report, archive=True), "reportSha256": report_hash,
                                  "archiveSha256": args.archive_sha256, "dockerTarSha256": tar_hash}
            staged_outputs.append(archive_report)
            if getattr(args, "archive_sbom", False):
                # What a later scan of the same image reads instead of rebuilding it.
                archive_sbom = work / "archive.syft.json"
                run([tools / "bin/syft", "docker-archive:" + str(archive_path), "-o", "syft-json"],
                    env, work, archive_sbom, timeout=900)
                staged_outputs.append(archive_sbom)
            archive_path.unlink()

        STAGE = "runtime closure consistency check"
        after, _ = closure_evidence(tools, root, helpers, work, env, "after")
        require(after["inventorySha256"] == closure["inventorySha256"])
        if before_root is not None:
            previous_after, _ = closure_evidence(tools, before_root, helpers, work, env, "original-after")
            require(previous_after == baseline)
        summary["blocked"] = closure["blocked"] or summary.get("archive", {}).get("blocked", False)
        check_cancelled()
        STAGE = "receipt publication"
        for result in staged_outputs:
            result.rename(output / result.name)
        receipt = work / "summary.json"
        receipt.write_text(json.dumps(summary, indent=2) + "\n")
        receipt.rename(output / receipt.name)
    print(json.dumps({"blocked": summary["blocked"]}))
    return int(summary["blocked"])


def failure_kind(error):
    """Name a failure without its message, which can quote scanner input."""
    code = f" {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else ""
    return type(error).__name__ + code


def main():
    os.umask(0o077)
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, cancel)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before-rewrite-root")
    parser.add_argument("--renamed", action="append", nargs=2, metavar=("OLD", "NEW"),
                        help="a store name the rewrite changes, such as a newer library")
    parser.add_argument("--unversioned", action="append", metavar="NAME",
                        help="a reviewed component that carries no version and is not matched")
    parser.add_argument("--db-dir", type=Path,
                        help="private directory that keeps the imported database for the next audit of one run")
    parser.add_argument("--archive-sbom", action="store_true", help="also keep a Syft SBOM of the archive")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("OLD", "NEW"))
    for option in ("tools", "db-archive", "output", "archive"):
        parser.add_argument("--" + option, type=Path)
    for option in ("closure", "db-sha256", "archive-sha256"):
        parser.add_argument("--" + option)
    args = parser.parse_args()
    scan_options = (args.tools, args.db_archive, args.output, args.closure, args.db_sha256)
    try:
        if args.compare:
            require(all(option is None for option in (*scan_options, args.archive, args.archive_sha256, args.before_rewrite_root)))
            return compare(*args.compare)
        if any(option is None for option in scan_options):
            parser.error("scan requires --tools, --closure, --db-archive, --db-sha256 and --output")
        if (args.archive is None) != (args.archive_sha256 is None):
            parser.error("the optional archive requires its SHA-256")
        return scan(args)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, EOFError, OverflowError,
            RecursionError, zlib.error, subprocess.SubprocessError) as error:
        if args.compare:
            print("SBOM audit comparison incomplete; check the input receipts.", file=sys.stderr)
        else:
            print(f"SBOM audit incomplete during {STAGE} ({failure_kind(error)}); scanner output suppressed.",
                  file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
