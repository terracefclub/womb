#!/usr/bin/env python3
"""Turn a hosted Windmill workspace export into a reviewed import plan for Terrace's Windmill. docs/hosted-import.md

    tools/windmill-import-plan.py EXPORT.tar PLAN_DIRECTORY [--accept ITEM_FILE ...]

Reads the archive without unpacking it, contacts nothing and writes two new files: `import.json`, the API calls in
order, and `report.json`, names only. A secret variable, and whatever is named or shaped like a credential, is emptied and
listed for a person to enter again. Code and sentences are searched too: a script or flow whose code seems to hold a
credential is withheld and listed by line, never quoted; `--accept` plans it once a person has read it. Schedules arrive
switched off, and anything that receives events from outside is left out.
"""
import base64
import json
import math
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
SHELLS = ("bash", "powershell", "nu")
PROVEN = {"python3", "bash"}  # what the demonstration and the source build's proofs run
SECRET_FIELD = re.compile(r"pass|pwd|secret|token|key|credential|private|auth|dsn|connection|webhook|cookie|session|signature|salt|cert", re.IGNORECASE)
SECRET_VALUE = re.compile(r"PRIVATE KEY-----|://[^\s@]{1,2000}@|\b(Bearer|Basic) \S{6}|\b(xox[a-z]-|gh[pousr]_|github_pat_|glpat-|sk[-_]|AKIA|AIza|eyJ)\w|hooks\.slack\.com/services/.")
DESCRIPTIVE = {"type", "expr", "description", "title", "format", "originalType", "order", "required", "concurrency_key", "custom_concurrency_key", "debounce_key"}  # what a form or a flow says about a field
REFERENCE = re.compile(r"\$(var|res):[A-Za-z0-9_./-]+")
PATH = re.compile(r"[fu]/[A-Za-z0-9_-]+/[A-Za-z0-9_./ -]+")
WORDS = r"(?:pass(?:word|wd|code|phrase)?|pwd|secret|token|api[ _-]?key|access[ _-]?key|private[ _-]?key|credentials?)"
# Text that is code or a sentence: each rule names what it saw; its last group, if any, is the suspected value. Every
# repetition is bounded, so that a long line cannot take hours.
NAMED = "value given to a credential's name"
RULES = [
    ("private key", re.compile(r"PRIVATE KEY-----")),
    ("known token format", re.compile(r"\b(?:xox[a-z]-|gh[pousr]_|github_pat_|glpat-|sk[-_]|rk_(?:live|test)_|whsec_|AKIA|AIza|eyJ)[\w-]{8}|hooks\.slack\.com/services/\w")),
    ("known token format", re.compile(r"\bSG\.[\w-]{16,80}\.[\w-]{16,80}|\b[0-9a-f]{32}-us\d{1,2}\b")),
    (NAMED, re.compile(WORDS + r"\w{0,40}[\"'\]]{0,3}\s{0,20}(?:=>|=|:|,)\s{0,20}(?:base64_decode|(?:base64\.)?b64decode|atob|Buffer\.from)\s{0,9}\(\s{0,9}b?[\"'`]([^\"'`\n]{4,400})", re.IGNORECASE)),
    ("authorization header", re.compile(r"\b(?:Bearer|Basic)\s{1,9}(?=[\w.~+/=-]{0,400}\d)[\w.~+/=-]{8}")),
    ("password on a command line", re.compile(r"(?:\s-u|--user)[ =][\"']?[^\s:\"'${]{1,99}:([^\s\"'${]{4,400})")),
    ("password on a command line", re.compile(r"--" + WORDS + r"[ =][\"']?([^\s\"'$({-][^\s\"']{5,400})", re.IGNORECASE)),
    (NAMED, re.compile(WORDS + r"\w{0,40}[\"'\]]{0,3}\s{0,20}(?::\s{0,9}\w{1,40}\s{0,9})?(?:=>|:=|[=!]=|=|:|,)=?\s{0,20}[a-z]?[\"'`]([^\"'`\n]{6,400})[\"'`]", re.IGNORECASE)),
    (NAMED, re.compile(WORDS + r"\w{0,40}(?:=|:\s{0,9})((?=[^\s\"'`]{0,400}\d)[^\s\"'`$(){}\[\].,;]{6,400})", re.IGNORECASE)),
    ("credential in a sentence", re.compile(r"\b" + WORDS + r"\b[^\S\n]{0,9}(?:\bis\b|\bwas\b|:|->)[^\S\n]{0,9}[\"'`]?([^\s\"'`(){}\[\],;]{6,400})", re.IGNORECASE)),
]
# WordPress: what wp-config.php and PHP's serialize(), which keeps options and post meta, put under a credential's name.
CONSTANT = r"\bdefine\s{0,9}\(\s{0,40}[\"'](?:%s)[\"']\s{0,40},\s{0,40}(?:'((?:[^'\\\n]|\\.){4,400})'|\"((?:[^\"\\\n]|\\.){4,400})\")"
SERIALIZED = r"s:\d{1,7}:\\{0,3}\"[\w\\*.: -]{0,60}?(?:%s)[\w\\*.: -]{0,60}?\\{0,3}\";s:\d{1,7}:\\{0,3}\"((?:(?!\\{0,3}\";)[^\n]){4,400})"
SURE = r"(?<!com)pass(?!ion|enger)|pwd|secret|token|credential|salt|(?:api|auth|private|access|client|licen[cs]e|nonce|logged_in)[_-]?key"
# Any other "..._key" (a meta_key, a sort_key) holds a credential only where the value has both letters and digits.
UNSURE = [("wp-config constant", re.compile(CONSTANT % r"\w{0,60}_KEY", re.IGNORECASE)), ("serialized PHP value", re.compile(SERIALIZED % r"[_-]key", re.IGNORECASE))]
RULES += [("wp-config constant", re.compile(CONSTANT % rf"\w{{0,60}}(?:{SURE})\w{{0,20}}", re.IGNORECASE)), ("serialized PHP value", re.compile(SERIALIZED % SURE, re.IGNORECASE)), *UNSURE]
SHELL = (NAMED, re.compile(WORDS + r"\w{0,40}=([^\s\"'`$(]{6,400})", re.IGNORECASE))
ORDINARY = re.compile(r"(?:required|missing|invalid|needed|stored|expired|optional|passed|string|number|boolean|unknown|undefined|bearer|basic|always|never|checked|correct|wrong|loaded|created|changed|rotated|entered|given|taken|provided|configured|encrypted|enabled|disabled|true|false|hidden|redacted|example|https?://[^\s@?]*|[fu]/[\w-]+/[\w./ -]+|\$(?:var|res):.*)[.!?]?", re.IGNORECASE)
RUN = re.compile(r"[A-Za-z0-9+/_=-]{20,}")
ENCODED = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
# A WordPress application password as it is shown: six groups of four.
APPLICATION = re.compile(r"(?<![\w-])(?=([A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){5})(?![\w-]))")  # looked ahead: try every word
PAIRS = {"name": "value", "key": "value", "header": "value", "meta_key": "meta_value", "option_name": "option_value"}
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


def random_looking(run):
    """Letters and digits mixed as no word or identifier mixes them. Lower case only is not recognised."""
    kinds = ["d" if c.isdigit() else "u" if c.isupper() else "l" if c.islower() else "" for c in run]
    letters = [kind for kind in kinds if kind]
    if letters.count("d") < 2 or len(set(letters)) < 2:
        return False
    if re.fullmatch(r"[0-9a-f-]{32,}|[0-9A-F-]{32,}", run):
        return True
    entropy = -sum(n / len(run) * math.log2(n / len(run)) for n in (run.count(c) for c in set(run)))
    return entropy >= 3.3 and sum(a != b for a, b in zip(letters, letters[1:])) >= 0.38 * len(letters)


def suspicious(value):
    """Not a word this tool knows, a reference, or the name of a credential (`new_password`, `HOSTED_API_TOKEN`)."""
    name = re.search(WORDS, value, re.IGNORECASE) and re.fullmatch(r"\$?[a-z_-]+|\$?[A-Z_]+|[a-z]+(?:[A-Z][a-z]+)+", value)
    return not ORDINARY.fullmatch(value) and not name and not re.fullmatch(r"\$?\{.*\}|<.*>|\*+|\.+|x+", value, re.IGNORECASE)


def application_password(value):
    """Mixed as six words are not: in most groups a digit among letters, or a capital after a small letter."""
    return sum(bool(re.search(r"[a-z][A-Z]|[A-Za-z]\d|\d[A-Za-z]", group)) for group in value.split(" ")) >= 3


def decoded(run):
    """The text a run of base64 wraps, or None if it is not text."""
    try:
        text = base64.b64decode(run.rstrip("=") + "=" * (-len(run.rstrip("=")) % 4), "-_" if "-" in run or "_" in run else None, validate=True).decode("utf-8")
    except ValueError:
        return None
    # PHP separates the parts of a serialized object's names with NUL.
    text = re.sub("[\0\f\ufeff\xa0]", " ", text)
    return text if text.replace("\n", "").replace("\r", "").replace("\t", "").isprintable() else None


def scan(text, shell=False, entropy=True, wrapped=2):
    """Suspected credentials in code or a sentence, as (line number, first rule that fits). Never the text itself."""
    found = {}
    for number, line in enumerate(text.splitlines(), 1):
        for name, rule in [*RULES, *([SHELL] if shell else [])]:
            values = (match[match.lastindex] if match.groups() else None for match in rule.finditer(line))
            if (name, rule) in UNSURE:
                values = (value for value in values if re.search(r"\d", value) and re.search("[A-Za-z]", value))
            if any(value is None or suspicious(value) for value in values):
                found.setdefault(number, name)
        for match in re.finditer(r"://([^\s@\"'`]{1,400})@", line):
            user, _, password = re.sub(r"\$?\{[^}]*\}|\$\w+|%s", "", match[1]).partition(":")
            if password and not re.match(r"\d+/", password) or any(random_looking(run[0]) for run in RUN.finditer(user)):
                found.setdefault(number, "address with a password")
        if any(application_password(match[1]) for match in APPLICATION.finditer(line)):
            found.setdefault(number, "application password")
        # What base64 wraps is searched like a line of its own, a second wrapping too; it is never judged by looks alone.
        if wrapped and any((inner := decoded(match[0])) and scan(inner, shell, False, wrapped - 1) for match in ENCODED.finditer(line)):
            found.setdefault(number, "credential wrapped in base64")
        if entropy and any(random_looking(match[0]) for match in RUN.finditer(line)):
            found.setdefault(number, "random-looking text")
    return list(found.items())


def leaves(value):
    if isinstance(value, (dict, list)):
        return [leaf for item in (value.values() if isinstance(value, dict) else value) for leaf in leaves(item)]
    return [value]


def redact(value, path, found, form=False, secret=False, field=None, accepted=False, code=None):
    """`value` without its credentials: whatever sits under a field named like one, or looks like one, or holds one in a
    sentence unless the item is `accepted`. References to variables stay. In a `form` (an input form or a flow) so do the
    words that describe a field, and code, which goes to `code` as (path, text) to be searched."""
    if value in ("", None, {}, []) or isinstance(value, bool) or REFERENCE.fullmatch(str(value)):
        return value
    if secret and not form and isinstance(value, (dict, list)) and all(REFERENCE.fullmatch(str(leaf)) for leaf in leaves(value)):
        return value
    if (secret and not (form and (isinstance(value, (dict, list)) or field in DESCRIPTIVE))) or isinstance(value, str) and SECRET_VALUE.search(value):
        found.append(path)
        return ""
    if isinstance(value, str) and not accepted and scan(value):
        found.append(path)
        return ""
    if isinstance(value, dict):
        if any(scan(key) for key in value) and not accepted:
            found.append(path + " (a field's name)")
            return ""
        # {"name": "Authorization", "value": ...}, or a WordPress option or post meta row: the name decides about the value beside it.
        pairs = {names: beside for names, beside in PAIRS.items() if isinstance(value.get(names), str) and beside in value}
        secrets = {beside for names, beside in pairs.items() if SECRET_FIELD.search(value[names])}
        # WordPress's own column names hold a name, never a secret; "key" alone may be one.
        labels = set(pairs) | set(pairs.values()) if secrets else set(pairs) & {"meta_key", "option_name"}
        kind = value.get("type")
        literal = {"static": {"value"}, "branchone": set()}.get(kind if isinstance(kind, str) else "", {"default"})  # data inside the form
        source = {"rawscript": "content", "javascript": "expr", None: "expr"}.get(kind if isinstance(kind, str) else None) if form and code is not None else None
        sources = {source, "lock"} if source == "content" else {source}
        for key in sorted(filter(None, sources)):
            if isinstance(value.get(key), str):
                # A lock file is full of checksums, which look random.
                code.append((f"{path}.{key}", value[key], value.get("language") in SHELLS, key != "lock"))
        return {key: item if key in sources and isinstance(item, str) else redact(item, f"{path}.{key}", found, form and key not in literal, secret or (key in secrets if key in labels else bool(SECRET_FIELD.search(key))), key, accepted, code)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, path, found, form, secret, field, accepted, code) for item in value]
    return value


def plan(files, accept=()):
    report = {"schema": 1, "imported": {}, "secretsToEnter": [], "codeToRead": [], "schedulesSwitchedOff": [], "leftOut": [], "settingsToRepeat": [], "languagesToTest": [], "missingReferences": []}
    calls = {kind: [] for kind in ["folders", "resourceTypes", "variables", "resources", "scripts", "flows", "schedules"]}
    folders, used = set(), set()

    def add(kind, route, body):
        calls[kind].append({"method": "POST", "route": "/w/terrace/" + route, "body": body})

    # Both speak of the item in the file `name`, which a person can accept.
    def clean(value, path, form=False, code=None):
        return redact(value, path, report["secretsToEnter"], form, accepted=name in accept, code=code)

    def withheld(code):
        """Code is never altered: with a suspected credential in it the whole item waits for a person."""
        if name in accept:
            return False
        lines = [f"{place}:{line} ({rule})" for place, text, *rest in code for line, rule in scan(text, *rest)]
        report["codeToRead"] += lines
        return bool(lines)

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
            texts = {**words(data, path), "schema": clean(data.get("schema"), path, form=True)}
            if withheld([(sources[0], files[sources[0]], language in SHELLS), (path + ".lock", data.get("lock") or "", False, False)]):
                continue
            if extra := sorted(key for key in data if data[key] and key not in SCRIPT):
                report["settingsToRepeat"].append(f"{path}: {', '.join(extra)}")
            if language not in PROVEN:
                report["languagesToTest"].append(f"{path} ({language})")
            add("scripts", "scripts/create", {"path": path, "content": files[sources[0]], "language": language, **texts, "lock": data.get("lock"), "kind": data.get("kind") or "script"})
        elif name.endswith(".flow.json"):
            if path := path_of(name, ".flow.json"):
                data, code = json.loads(text), []
                body = {"path": path, **words(data, path), "value": clean(data["value"], path, form=True, code=code), "schema": clean(data.get("schema"), path, form=True, code=code)}
                if not withheld(code):
                    add("flows", "flows/create", body)
        elif name.endswith(".variable.json"):
            if path := path_of(name, ".variable.json"):
                data = json.loads(text)
                if data["is_secret"]:
                    report["secretsToEnter"].append(path)
                value = "" if data["is_secret"] else redact(data["value"], path, report["secretsToEnter"], secret=bool(SECRET_FIELD.search(path.rsplit("/", 1)[1])), accepted=name in accept)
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


def main(archive, output, accept):
    files = read(archive)
    if unknown := [name for name in accept if name not in files]:
        raise Refused(f"{len(unknown)} --accept file(s) are not in the archive")
    if any(not name.endswith(".json") for name in accept):
        raise Refused("--accept takes an item's .json file, not its code")
    calls, report = plan(files, accept)
    output = Path(output)
    output.mkdir(mode=0o700)
    for name, value in [("import.json", calls), ("report.json", report)]:
        with os.fdopen(os.open(output / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(value, file, indent=2)
    print(f"Planned {len(calls)} calls. Secrets to enter by hand: {len(report['secretsToEnter'])}. Lines of code to read, their items withheld: {len(report['codeToRead'])}. Review {output}/report.json.")


if __name__ == "__main__":
    accepted = sys.argv[4:] if sys.argv[3:4] == ["--accept"] else []
    if len(sys.argv) != 3 and not accepted:
        sys.exit(__doc__)
    try:
        main(*sys.argv[1:3], accepted)
    except Refused as error:
        sys.exit(f"windmill-import-plan: refused: {error}")
    except (OSError, tarfile.TarError, ValueError, KeyError, TypeError, AttributeError) as error:
        sys.exit(f"windmill-import-plan: refused: not a readable workspace export ({type(error).__name__})")
