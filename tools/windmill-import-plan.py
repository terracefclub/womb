#!/usr/bin/env python3
"""Turn a hosted Windmill workspace export into a reviewed import plan for Terrace's Windmill. docs/hosted-import.md

    tools/windmill-import-plan.py EXPORT.tar PLAN_DIRECTORY

Reads the archive without unpacking it, contacts nothing and writes two new files: `import.json`, the API calls in
order, and `report.json`, names only. A secret variable, and whatever is named or shaped like a credential, is emptied and
listed for a person to enter again; script code is copied as it is. Schedules arrive switched off, and anything that receives events from outside is left out.
"""
import json
import os
from pathlib import Path
import re
import sys
import tarfile

LANGUAGES = {".py": "python3", ".sh": "bash", ".bun.ts": "bun", ".deno.ts": "deno", ".fetch.ts": "nativets", ".ts": "bun", ".go": "go", ".pg.sql": "postgresql",
             ".my.sql": "mysql", ".ps1": "powershell", ".gql": "graphql", ".php": "php", ".rs": "rust",
             ".bq.sql": "bigquery", ".ms.sql": "mssql", ".sf.sql": "snowflake", ".odb.sql": "oracledb", ".duckdb.sql": "duckdb", ".nu": "nu", ".java": "java", ".cs": "csharp",
             ".rb": "ruby", ".playbook.yml": "ansible"}
SCHEDULE = {"schedule", "timezone", "script_path", "is_flow", "args", "enabled", "path", "email", "edited_by", "edited_at", "summary", "description"}
SCRIPT = {"summary", "description", "schema", "lock", "kind", "path", "is_template"}
PROVEN = {"python3", "bash"}  # what the demonstration and the source build's proofs run
SECRET_FIELD = re.compile(r"pass|pwd|secret|token|key|credential|private|auth|dsn|connection|webhook|cookie|session|signature|salt|cert", re.IGNORECASE)
SECRET_VALUE = re.compile(r"PRIVATE KEY-----|://[^\s@]+@|\b(Bearer|Basic) \S{6}|\b(xox[a-z]-|gh[pousr]_|github_pat_|glpat-|sk[-_]|AKIA|AIza|eyJ)\w|hooks\.slack\.com/services/.")
DESCRIPTIVE = {"type", "expr", "description", "title", "format", "originalType", "order", "required", "concurrency_key", "custom_concurrency_key", "debounce_key"}  # what a form or a flow says about a field
REFERENCE = re.compile(r"\$(var|res):[A-Za-z0-9_./-]+")
PATH = re.compile(r"[fu]/[A-Za-z0-9_-]+/[A-Za-z0-9_./ -]+")
LIMIT, TOTAL, FILES = 4 * 1024 * 1024, 64 * 1024 * 1024, 5000


class Refused(Exception):
    """The message carries no content of the export."""


def read(archive):
    files, total, entries = {}, 0, 0
    with open(archive, "rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - 1024))
        if size < 1024 or file.read().strip(b"\0"):
            raise Refused("the archive has no end marker: the download is incomplete, or it is compressed")
    with tarfile.open(archive, "r:") as tar:
        for member in tar:
            parts, total, entries = member.name.split("/"), total + member.size, entries + 1
            if entries > FILES or member.size > LIMIT or total > TOTAL:
                raise Refused("the archive is larger than a workspace export")
            if member.isdir():
                continue
            if not member.isfile() or member.name.startswith("/") or any(part in ("", ".", "..") for part in parts) or member.name in files:
                raise Refused("the archive holds a link, a repeated name or a path that leaves it")
            files[member.name] = tar.extractfile(member).read().decode("utf-8")
        tar.fileobj.seek(tar.offset)
        if tar.fileobj.read().strip(b"\0"):
            raise Refused("the archive is damaged: more follows its end marker")
    if "encryption_key.json" in files:
        raise Refused("the archive holds the workspace encryption key; delete it and export again without include_key")
    return files


def leaves(value):
    if isinstance(value, (dict, list)):
        return [leaf for item in (value.values() if isinstance(value, dict) else value) for leaf in leaves(item)]
    return [value]


def redact(value, path, found, form=False, secret=False, field=None):
    """`value` without its credentials: whatever sits under a field named like one, or looks like one. References to
    variables stay. In a `form` (an input form or a flow) so do the words that describe a field."""
    if value in ("", None, {}, []) or isinstance(value, bool) or REFERENCE.fullmatch(str(value)):
        return value
    if secret and not form and isinstance(value, (dict, list)) and all(REFERENCE.fullmatch(str(leaf)) for leaf in leaves(value)):
        return value
    if (secret and not (form and (isinstance(value, (dict, list)) or field in DESCRIPTIVE))) or isinstance(value, str) and SECRET_VALUE.search(value):
        found.append(path)
        return ""
    if isinstance(value, dict):
        # {"name": "Authorization", "value": ...}: the name decides about the value beside it.
        named = any(isinstance(value.get(key), str) and SECRET_FIELD.search(value[key]) for key in ("name", "key", "header"))
        kind = value.get("type")
        literal = {"static": {"value"}, "branchone": set()}.get(kind if isinstance(kind, str) else "", {"default"})  # data inside the form
        code = {"rawscript": "content", "javascript": "expr", None: "expr"}.get(kind if isinstance(kind, str) else None) if form else None
        return {key: item if key == code and isinstance(item, str) else redact(item, f"{path}.{key}", found, form and key not in literal, secret or (key == "value" if named and key in ("name", "key", "header", "value") else bool(SECRET_FIELD.search(key))), key)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, path, found, form, secret, field) for item in value]
    return value


def plan(files):
    report = {"schema": 1, "imported": {}, "secretsToEnter": [], "schedulesSwitchedOff": [], "leftOut": [], "settingsToRepeat": [], "languagesToTest": [], "missingReferences": []}
    calls = {kind: [] for kind in ["folders", "resourceTypes", "variables", "resources", "scripts", "flows", "schedules"]}
    folders, used = set(), set()

    def add(kind, route, body):
        calls[kind].append({"method": "POST", "route": "/w/terrace/" + route, "body": body})

    def clean(value, path, form=False):
        return redact(value, path, report["secretsToEnter"], form)

    def words(data, path):
        return {key: clean(data.get(key) or "", f"{path}.{key}") for key in ("summary", "description")}

    def path_of(name, suffix):
        path = name.removesuffix(suffix)
        if not PATH.fullmatch(path):
            raise Refused("an item's path is not a Windmill path")
        if path.startswith("u/"):
            report["leftOut"].append(f"{path} (personal: its owner copies it into a folder first)")
            return None
        folders.add(path.split("/")[1])
        return path

    for name, text in sorted(files.items()):
        used.add(name)
        if name.endswith(".script.json"):
            if not (path := path_of(name, ".script.json")):
                continue
            sources = sorted((other for other in files if other.startswith(path + ".") and other[len(path):] in LANGUAGES), key=len, reverse=True)
            if len(sources) != 1:
                report["leftOut"].append(f"{path} (no single source file in a known language)")
                continue
            used.add(sources[0])
            language, data = LANGUAGES[sources[0][len(path):]], json.loads(text)
            if extra := sorted(key for key in data if data[key] and key not in SCRIPT):
                report["settingsToRepeat"].append(f"{path}: {', '.join(extra)}")
            if language not in PROVEN:
                report["languagesToTest"].append(f"{path} ({language})")
            add("scripts", "scripts/create", {"path": path, "content": files[sources[0]], "language": language, **words(data, path), "schema": clean(data.get("schema"), path, form=True), "lock": data.get("lock"), "kind": data.get("kind") or "script"})
        elif name.endswith(".flow.json"):
            if path := path_of(name, ".flow.json"):
                data = json.loads(text)
                add("flows", "flows/create", {"path": path, **words(data, path), "value": clean(data["value"], path, form=True), "schema": clean(data.get("schema"), path, form=True)})
        elif name.endswith(".variable.json"):
            if path := path_of(name, ".variable.json"):
                data = json.loads(text)
                if data["is_secret"]:
                    report["secretsToEnter"].append(path)
                value = "" if data["is_secret"] else redact(data["value"], path, report["secretsToEnter"], secret=bool(SECRET_FIELD.search(path.rsplit("/", 1)[1])))
                add("variables", "variables/create", {"path": path, "is_secret": data["is_secret"], "description": words(data, path)["description"], "value": value})
        elif name.endswith(".resource.json"):
            if path := path_of(name, ".resource.json"):
                data = json.loads(text)
                add("resources", "resources/create", {"path": path, "value": clean(data["value"], path), "resource_type": data["resource_type"], "description": words(data, path)["description"]})
        elif name.endswith(".resource-type.json"):
            data, kind = json.loads(text), name.removesuffix(".resource-type.json")
            add("resourceTypes", "resources/type/create", {"name": kind, "schema": clean(data.get("schema"), kind, form=True), "description": words(data, kind)["description"]})
        elif name.endswith(".schedule.json"):
            if path := path_of(name, ".schedule.json"):
                data = json.loads(text)
                report["schedulesSwitchedOff"].append(path)
                if extra := sorted(key for key in data if data[key] and key not in SCHEDULE):
                    report["settingsToRepeat"].append(f"{path}: {', '.join(extra)}")
                add("schedules", "schedules/create", {"path": path, "enabled": False, **{key: data.get(key) for key in ["schedule", "timezone", "script_path", "is_flow"]}, "args": clean(data.get("args"), path)})
        elif name.endswith("folder.meta.json") and len(name.split("/")) == 3:
            folders.add(name.split("/")[1])
        elif not any(name.endswith(suffix) for suffix in LANGUAGES):
            report["leftOut"].append(name)
        else:
            used.discard(name)
    report["leftOut"] += [name + " (source without a script)" for name in sorted(set(files) - used) if not name.startswith("u/")]
    for folder in sorted(folders):
        add("folders", "folders/create", {"name": folder})
    known = {call["body"].get("path") for kind in ["variables", "resources"] for call in calls[kind]}
    everything = json.dumps(calls)
    for match in sorted({found.group(0) for found in REFERENCE.finditer(everything)}):
        if match[5:] not in known:
            report["missingReferences"].append(match)
    report["imported"] = {kind: len(items) for kind, items in calls.items()}
    return [call for items in calls.values() for call in items], report


def main(archive, output):
    calls, report = plan(read(archive))
    output = Path(output)
    output.mkdir(mode=0o700)
    for name, value in [("import.json", calls), ("report.json", report)]:
        with os.fdopen(os.open(output / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(value, file, indent=2)
    print(f"Planned {len(calls)} calls. Secrets to enter by hand: {len(report['secretsToEnter'])}. Review {output}/report.json.")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    try:
        main(*sys.argv[1:])
    except Refused as error:
        sys.exit(f"windmill-import-plan: refused: {error}")
    except (OSError, tarfile.TarError, ValueError, KeyError, TypeError, AttributeError) as error:
        sys.exit(f"windmill-import-plan: refused: not a readable workspace export ({type(error).__name__})")
