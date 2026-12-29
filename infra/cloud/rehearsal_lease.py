"""Private Hetzner rehearsal lease. Only this tool's cleanup path writes to the API."""

import argparse
import base64
import fcntl
import http.client
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


LABEL = "terrace-rehearsal"
DELETION_ORDER = ("servers", "primary_ips", "firewalls", "ssh_keys")
INVENTORY = (*DELETION_ORDER, "volumes", "networks", "floating_ips", "load_balancers",
             "placement_groups", "certificates", "snapshots", "backups")
PHASES = ("original", "replacement")
ROLES = ("app", "relay")
PRODUCTION_PAIR_STARTED = "production-pair-started.json"
PRODUCTION_PAIR_PROOF = "production-pair-recovery-verified.json"
ERROR_BODY_LIMIT = 8 * 1024
ERROR_BODY_SECONDS = 3.0
ANSWER_LIMIT = 4 * 1024  # what a detach record keeps of the provider's answer
# How long a firewall may list only deleted servers before the clean-up detaches them itself (inside its 370 s).
DETACH_AFTER_SECONDS = 180
CLEANUP_SECONDS = 370
LOCATION_PATTERN = r"[a-z]{3}[0-9]{0,2}"


class Rejected(ValueError):
    pass


class Retryable(OSError):
    pass


class StaleFirewall(Retryable):
    """The firewall lists nothing but servers that are no longer in the server list."""

    def __init__(self, firewall):
        super().__init__("firewall still lists a deleted server")
        self.firewall = firewall


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def console_url(url, server_id):
    """Validate a provider console URL without interpreting its opaque grant."""
    if not isinstance(url, str) or len(url) > 1024 or not re.fullmatch(r"[!-~]+", url):
        raise Rejected("console URL format rejected")
    try:
        endpoint = urlsplit(url)
        query = parse_qs(endpoint.query, strict_parsing=True, max_num_fields=3)
    except ValueError:
        raise Rejected("console URL format rejected") from None
    if (endpoint.scheme != "wss" or endpoint.netloc not in ("console.hetzner.cloud", "web-console.hetzner.cloud")
            or endpoint.fragment or endpoint.geturl() != url):
        raise Rejected("console endpoint rejected")
    if (endpoint.netloc == "console.hetzner.cloud" and endpoint.path == "/" and set(query) == {"server_id", "token"}
            and query["server_id"] == [str(server_id)] and len(query["token"]) == 1
            and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", query["token"][0])):
        return url
    if (endpoint.netloc == "web-console.hetzner.cloud" and endpoint.path == "/pp"
            and set(query) == {"data", "nonce", "tag"} and all(len(values) == 1 for values in query.values())):
        try:
            decoded = {name: base64.b64decode(values[0], validate=True) for name, values in query.items()}
        except ValueError:
            raise Rejected("console grant encoding rejected") from None
        if (0 < len(decoded["data"]) <= 512 and len(decoded["nonce"]) == 12 and len(decoded["tag"]) == 16
                and all(base64.b64encode(value).decode("ascii") == query[name][0] for name, value in decoded.items())):
            return url
    raise Rejected("console grant scope rejected")


def read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        first = os.fstat(fd)
        if (not stat.S_ISREG(first.st_mode) or first.st_uid != os.geteuid()
                or stat.S_IMODE(first.st_mode) != 0o600 or first.st_nlink != 1
                or not 1 <= first.st_size <= limit):
            raise Rejected("private input rejected")
        data = stream.read(limit + 1)
        last = os.fstat(fd)
        if (len(data) != first.st_size or first.st_mtime_ns != last.st_mtime_ns
                or first.st_ctime_ns != last.st_ctime_ns):
            raise Rejected("private input changed")
        return data


def private_directory(path):
    path = Path(path)
    info = path.lstat()
    if (not path.is_absolute() or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700
            or any((p / ".git").exists() for p in (path, *path.resolve().parents))):
        raise Rejected("private directory rejected")
    return path


def write_private(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent) as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def cohort_roles(config, phase):
    """Return the exact host roles of a reviewed cohort input.

    The default cohort is the app and relay pair. An original input may instead
    select the relay-only console probe (`"probeOnly": true`) or the single
    installable app host (`"roles": ["app"]`), never both.
    """
    probe_only = "probeOnly" in config
    single_app = "roles" in config
    if phase not in PHASES or (probe_only and single_app):
        raise Rejected("cohort shape rejected")
    if probe_only:
        if phase != "original" or config["probeOnly"] is not True:
            raise Rejected("console probe flag rejected")
        return ("relay",)
    if single_app:
        if phase != "original" or type(config["roles"]) is not list or config["roles"] != ["app"]:
            raise Rejected("single-host cohort roles rejected")
        return ("app",)
    return ROLES


def parse_json(data):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise Rejected("duplicate JSON key")
        return result

    def invalid(_value):
        raise Rejected("invalid JSON constant")

    return json.loads(data, object_pairs_hook=unique, parse_constant=invalid)


def reviewed_phase_input(directory, phase):
    """Read only the phase input that authorized the recorded dispatch."""
    if phase not in PHASES:
        raise Rejected("reviewed phase rejected")
    dispatch = parse_json(read_private(directory / f"{phase}-dispatched.json", 4096))
    review_data = read_private(directory / phase / "review.json", 65536)
    input_data = read_private(directory / f"{phase}-input.json", 65536)
    review = parse_json(review_data)
    config = parse_json(input_data)
    probe_only = review.get("probeOnly", False)
    if (dispatch["reviewSha256"] != hashlib.sha256(review_data).hexdigest()
            or review["inputSha256"] != hashlib.sha256(input_data).hexdigest()
            or dispatch["run"] != config["run"] or config["phase"] != phase
            or type(probe_only) is not bool or ("probeOnly" in config) != probe_only
            or (probe_only and (phase != "original" or config["probeOnly"] is not True))):
        raise Rejected("phase no longer matches its dispatched review")
    roles = cohort_roles(config, phase)
    # Reviews always record their roles now. One written before the single-host
    # shape has none, and can only have authorized an input without `roles`.
    if (review["roles"] != list(roles)) if "roles" in review else ("roles" in config):
        raise Rejected("phase no longer matches its dispatched review")
    return config, review


def reviewed_probe_mode(directory, phase):
    config, _ = reviewed_phase_input(directory, phase)
    return "probeOnly" in config


def reviewed_roles(directory, phase):
    config, _ = reviewed_phase_input(directory, phase)
    return cohort_roles(config, phase)


def expected_names(run):
    if not re.fullmatch(r"[a-f0-9]{32}", run):
        raise Rejected("run ID rejected")
    prefix = "terrace-r-" + run
    servers = {f"{prefix}-{phase}-{role}" for phase in PHASES for role in ROLES}
    return {"servers": servers, "primary_ips": {f"{name}-ip" for name in servers},
            "firewalls": {prefix + "-firewall"}, "ssh_keys": {prefix + "-key"}}


def positive_id(value):
    if type(value) is not int or value <= 0:
        raise Rejected("resource ID rejected")
    return value


def snapshot_rows(inventory):
    if set(inventory) != set(INVENTORY):
        raise Rejected("inventory classes rejected")
    rows = {}
    for kind, items in inventory.items():
        rows[kind] = {positive_id(row["id"]): row for row in items}
        if len(rows[kind]) != len(items):
            raise Rejected("duplicate inventory identity")
    return rows


def baseline_identity(row):
    # Preserve all pre-existing resource identities and associations. Runtime status
    # may legitimately change outside this run and is not a deletion predicate.
    keys = ("name", "labels", "created", "assignee_id", "assignee_type", "server",
            "servers", "volumes", "private_net", "load_balancers", "applied_to",
            "auto_delete", "protection", "fingerprint", "ip")
    result = {key: row[key] for key in keys if key in row}
    if "public_net" in row:
        net = row["public_net"]
        result["publicAttachments"] = {
            "ipv4": (net.get("ipv4") or {}).get("id"), "ipv6": (net.get("ipv6") or {}).get("id"),
            "firewalls": [entry["id"] for entry in net["firewalls"]], "floating_ips": net["floating_ips"],
        }
    return result


def baseline_from(inventory):
    return {kind: {str(rid): baseline_identity(row) for rid, row in items.items()}
            for kind, items in snapshot_rows(inventory).items()}


def select_owned(run, baseline, inventory, phase):
    if phase not in ("original", "final") or set(baseline) != set(INVENTORY):
        raise Rejected("cleanup scope rejected")
    names = expected_names(run)
    owned = {kind: [] for kind in DELETION_ORDER}
    collisions = False
    for kind, rows in snapshot_rows(inventory).items():
        matched_names = set()
        for rid, row in rows.items():
            name = row.get("name")
            name_matches = name in names.get(kind, set())
            label_matches = row.get("labels", {}).get(LABEL) == run
            if not (name_matches or label_matches):
                continue
            if not (name_matches and label_matches) or str(rid) in baseline[kind]:
                collisions = True
                continue
            if name in matched_names:
                raise Rejected("ambiguous owned resource name")
            matched_names.add(name)
            if phase == "final" or (kind in ("servers", "primary_ips") and "-original-" in name):
                owned[kind].append(row)
    return owned, collisions


def require_disposable_server(server, owned, inventory):
    net = server["public_net"]
    ipv4 = (net.get("ipv4") or {}).get("id")
    assigned = {row["id"] for row in inventory["primary_ips"] if row["assignee_id"] == server["id"]}
    allowed_ips = {row["id"] for row in owned["primary_ips"] if row["name"] == server["name"] + "-ip"}
    firewall_ids = {row["id"] for row in owned["firewalls"]}
    expected_ip = {ipv4} if ipv4 is not None else set()
    if (assigned != expected_ip or not expected_ip <= allowed_ips
            or (net.get("ipv6") or {}).get("id") is not None or net["floating_ips"]
            or any(entry["id"] not in firewall_ids for entry in net["firewalls"])
            or server["volumes"] or server["private_net"] or server["load_balancers"]
            or any(row.get("created_from", {}).get("id") == server["id"] for row in inventory["backups"]
                   if row.get("created_from"))):
        raise Rejected("server has an unexpected attachment")


class Api:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, route, *, delete=False, missing=False, post=None):
        if delete and post is not None:
            raise Rejected("conflicting provider operation")
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json"}
        data = None
        if post is not None:
            data = json.dumps(post).encode()
            headers["Content-Type"] = "application/json"
        req = Request("https://api.hetzner.cloud/v1/" + route,
                      headers=headers, data=data, method="DELETE" if delete else "POST" if data is not None else "GET")
        try:
            with self.opener.open(req, timeout=8) as response:
                data = response.read(2 * 1024 * 1024 + 1)
        except HTTPError as error:
            with error:
                if (delete or missing) and error.code == 404:
                    return None
                if error.code in (409, 423, 429) or 500 <= error.code <= 599:
                    raise Retryable("provider request retryable") from None
                raise Rejected(self.failure(error)) from None
        except OSError:
            raise Retryable("provider connection retryable") from None
        if len(data) > 2 * 1024 * 1024:
            raise Rejected("provider response exceeds limit")
        return json.loads(data) if data else None

    def error_body(self, error):
        """A rejection's body, within ERROR_BODY_SECONDS and ERROR_BODY_LIMIT; raises when it cannot be read whole."""
        deadline = time.monotonic() + ERROR_BODY_SECONDS
        chunks, size = [], 0
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError
            chunk = error.read1(min(1024, ERROR_BODY_LIMIT + 1 - size))
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > ERROR_BODY_LIMIT:
                raise ValueError("body exceeds limit")
            chunks.append(chunk)

    def answer_text(self, body):
        """The answer as a detach record keeps it. Withheld whole when any 12 characters of the token are in it."""
        text = body.decode("utf-8", errors="replace")
        lowered, token = text.lower(), self.token.lower()
        if any(token[i:i + 12] in lowered for i in range(max(1, len(token) - 11))):
            return "(withheld: it repeats token text)"
        return text[:ANSWER_LIMIT]

    def detach(self, firewall_id, server_ids):
        """Take these servers off one firewall. Returns what the provider answered; never raises for a refusal."""
        route = f"firewalls/{positive_id(firewall_id)}/actions/remove_from_resources"
        data = json.dumps({"remove_from": [{"type": "server", "server": {"id": positive_id(sid)}}
                                           for sid in server_ids]}).encode()
        req = Request("https://api.hetzner.cloud/v1/" + route, data=data, method="POST",
                      headers={"Authorization": "Bearer " + self.token, "Accept": "application/json",
                               "Content-Type": "application/json"})
        status, body, actions = None, b"", []
        try:
            with self.opener.open(req, timeout=8) as response:
                status = response.status
                body = response.read(64 * 1024)
        except HTTPError as error:
            status = int(error.code)
            with error:
                try:
                    body = self.error_body(error)
                except (OSError, ValueError, AttributeError, http.client.HTTPException):
                    body = b""
        except (OSError, http.client.HTTPException):
            pass  # No answer, or a cut one: the record says so and the clean-up keeps reading the firewall.
        if status is not None and 200 <= status < 300:
            try:
                actions = [positive_id(action["id"]) for action in json.loads(body)["actions"]]
            except (ValueError, KeyError, TypeError, RecursionError):
                actions = []
        return {"httpStatus": status, "response": self.answer_text(body), "actions": actions}

    def failure(self, error):
        """Rejection text: the HTTP status and a well-formed error code only; nothing else of the response.

        The error body is read with read1 (one socket receive per call, never a loop over receives) under one
        monotonic deadline of ERROR_BODY_SECONDS (3 s) checked between reads, and a cap of ERROR_BODY_LIMIT
        (8 KiB; the provider's real error body is about 250 bytes). The worst case is therefore about
        ERROR_BODY_SECONDS plus one socket timeout (8 s), roughly 11 s, for the body of one rejection. On the
        deadline, the cap, a response without read1, a truncated body or any read or parse error the text
        carries the status only. The code must also be neither contained in nor containing the token.
        """
        text = f"provider request failed (HTTP {int(error.code)}"
        try:
            code = json.loads(self.error_body(error))["error"]["code"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError, AttributeError, http.client.HTTPException):
            code = None
        token = self.token.lower()
        if type(code) is str and re.fullmatch(r"[a-z0-9_]{1,64}", code) and token not in code and code not in token:
            text += ", " + code
        return text + ")"

    def inventory(self):
        inventory = {}
        for kind in INVENTORY:
            endpoint = "images" if kind in ("snapshots", "backups") else kind
            items = []
            for page in range(1, 21):
                query = {"per_page": 50, "page": page}
                if endpoint == "images":
                    query["type"] = {"snapshots": "snapshot", "backups": "backup"}[kind]
                body = self.request(endpoint + "?" + urlencode(query))
                items.extend(body[endpoint])
                next_page = body["meta"]["pagination"]["next_page"]
                if next_page is None:
                    inventory[kind] = items
                    break
                if next_page != page + 1:
                    raise Rejected("pagination rejected")
            else:
                raise Rejected("inventory exceeds limit")
        return inventory

    def listing(self, endpoint, query=None):
        """Read every page of one collection; GET only."""
        items = []
        for page in range(1, 21):
            body = self.request(endpoint + "?" + urlencode({**(query or {}), "per_page": 50, "page": page}))
            rows = body[endpoint]
            if not isinstance(rows, list):
                raise Rejected("listing rejected")
            items.extend(rows)
            next_page = body["meta"]["pagination"]["next_page"]
            if next_page is None:
                return items
            if next_page != page + 1:
                raise Rejected("pagination rejected")
        raise Rejected("listing exceeds limit")

    def delete(self, kind, rid):
        if kind not in DELETION_ORDER:
            raise Rejected("delete kind rejected")
        body = self.request(f"{kind}/{positive_id(rid)}", delete=True)
        return positive_id(body["action"]["id"]) if body and "action" in body else None

    def get(self, kind, rid):
        key = {"servers": "server", "primary_ips": "primary_ip", "firewalls": "firewall", "ssh_keys": "ssh_key"}[kind]
        body = self.request(f"{kind}/{positive_id(rid)}", missing=True)
        return body[key] if body else None

    def action_status(self, aid):
        action = self.request(f"actions/{positive_id(aid)}")["action"]
        if action["id"] != aid or action["status"] not in ("running", "success", "error"):
            raise Rejected("provider action rejected")
        return action["status"]


def delete_owned(api, kind, row, all_owned, inventory, *, cancelled=None):
    fresh = api.get(kind, row["id"])
    if fresh is None:
        return None
    if fresh["id"] != row["id"] or baseline_identity(fresh) != baseline_identity(row):
        raise Retryable("resource changed before deletion")
    if kind == "servers":
        require_disposable_server(fresh, all_owned, inventory)
    if kind == "primary_ips" and fresh["assignee_id"] is not None:
        raise Rejected("IP is still assigned")
    if kind == "firewalls" and fresh["applied_to"] != []:
        # The provider can list a server here long after it left the server list (over an hour on 2026-12-29).
        live = {server["id"] for server in inventory["servers"]}
        if any(entry["type"] != "server" or entry["server"]["id"] in live for entry in fresh["applied_to"]):
            raise Rejected("firewall is still applied")
        raise StaleFirewall(fresh)
    if cancelled is not None and cancelled():
        raise InterruptedError
    return api.delete(kind, fresh["id"])


def detach_deleted(api, run, firewall, created, *, cancelled=None):
    """Detach the run's own deleted servers from the run's own firewall, or refuse; returns the provider's answer."""
    if firewall.get("labels", {}).get(LABEL) != run:
        raise Rejected("firewall is still applied and lacks this run's lease label")
    servers = [positive_id(entry["server"]["id"]) for entry in firewall["applied_to"]]
    foreign = sorted(set(servers) - created)
    if foreign:
        raise Rejected("firewall still lists deleted server(s) that this run did not record as its own: "
                       + ", ".join(map(str, foreign)) + "; detach them by hand after checking whose they were")
    # The list alone is not proof: each one must also be unknown to the provider by its ID.
    if any(api.get("servers", sid) is not None for sid in servers):
        raise Retryable("a server left the list but still answers by its ID")
    if cancelled is not None and cancelled():
        raise InterruptedError
    answer = api.detach(firewall["id"], servers)
    return {"firewall": firewall["id"], "servers": servers, **answer}


def clean(api, manifest, phase, known, *, deadline, delay, pending=(),
          record_action=lambda _: None, record_owned=lambda _kind, _rid: None, record_detach=lambda _: None,
          detach_after=None, quiet_after=0, now=time.time, cancelled=None):
    observed = {kind: set(known.get(kind, ())) for kind in DELETION_ORDER}
    actions = dict.fromkeys(pending, "running")
    stable = 0
    stale_since, detached, last = {}, {}, ""
    while time.monotonic() < deadline:
        if cancelled is not None and cancelled():
            raise InterruptedError
        try:
            for aid, status in actions.items():
                if status == "running":
                    actions[aid] = api.action_status(aid)
            if "running" in actions.values():
                time.sleep(delay)
                continue
            inventory = api.inventory()
            all_owned, collisions = select_owned(manifest["run"], manifest["baseline"], inventory, "final")
            owned, _ = select_owned(manifest["run"], manifest["baseline"], inventory, phase)
            if phase == "original" and any("-replacement-" in r["name"] for rows in all_owned.values() for r in rows):
                raise Rejected("replacement already exists")
            # A replacement is only safe for the exact original IDs we backed up.
            # Final cleanup must still recover a partial create with no receipt.
            if phase == "original":
                for kind in ("servers", "primary_ips"):
                    live = {row["id"] for row in inventory[kind]}
                    matched = {row["id"] for row in owned[kind]}
                    if collisions or matched != live.intersection(known.get(kind, ())):
                        raise Rejected("live originals differ from the recorded cohort")
            # Re-list each dependency after deletion rather than assuming DELETE is synchronous.
            active = next((kind for kind in DELETION_ORDER if owned[kind]), None)
            for kind, rows in owned.items():
                for row in rows:
                    rid = row["id"]
                    if rid not in observed[kind]:
                        record_owned(kind, rid)
                        observed[kind].add(rid)
            if active:
                stable = 0
                for row in owned[active]:
                    try:
                        aid = delete_owned(api, active, row, all_owned, inventory, cancelled=cancelled)
                    except StaleFirewall as stale:
                        # One detach per clean-up; the next one (timer restart, resume-teardown) may try again.
                        since = stale_since.setdefault(row["id"], time.monotonic())
                        if row["id"] not in detached and time.monotonic() - since >= (
                                DETACH_AFTER_SECONDS if detach_after is None else detach_after):
                            detached[row["id"]] = result = detach_deleted(
                                api, manifest["run"], stale.firewall, observed["servers"], cancelled=cancelled)
                            # Its actions are only recorded, never waited for: the next read of the firewall is
                            # the check, and an action that hangs must not hold up this or a later clean-up.
                            record_detach(result)
                        raise
                    if aid is not None:
                        actions[aid] = "running"
                        record_action(aid)
            else:
                current = baseline_from(inventory)
                if collisions or any(str(rid) in current[kind] for kind, ids in observed.items() for rid in ids):
                    raise Rejected("owned identity did not disappear")
                expected = {kind: dict(rows) for kind, rows in manifest["baseline"].items()}
                if phase == "original":
                    for kind in ("firewalls", "ssh_keys"):
                        expected[kind].update({str(r["id"]): baseline_identity(r) for r in all_owned[kind]})
                if current != expected:
                    raise Rejected("inventory does not match expected baseline")
                if now() >= quiet_after:
                    stable += 1
                if stable == 3:
                    return {"phase": phase, "verifiedAbsent": {k: sorted(v) for k, v in observed.items()},
                            "baselinePreserved": True, "absenceReads": stable, "actions": actions}
        except Retryable as again:
            stable = 0
            last = str(again)
        time.sleep(delay)
    for result in detached.values():
        status = result["httpStatus"]
        last += "; its detach request " + ("got no answer" if status is None else f"was answered HTTP {int(status)}")
    raise Rejected("cleanup deadline elapsed" + (f" ({last})" if last else ""))


def availability(api, server_type, location):
    """Read-only stock check: does the provider list the server type in the location, and as available?

    One GET listing (server types by name); the decision comes from that row's `locations`. The provider
    calls `available` only an indicator, so passing does not guarantee that a later create succeeds.
    Deprecation of the type or of its entry in the location does not refuse; it is reported in `deprecated`.
    """
    if not re.fullmatch(r"[a-z][a-z0-9]{1,15}", server_type) or not re.fullmatch(LOCATION_PATTERN, location):
        raise Rejected("availability query rejected")
    types = [row for row in api.listing("server_types", {"name": server_type}) if row["name"] == server_type]
    if len(types) != 1:
        raise Rejected("server type unknown")
    row = types[0]
    type_id = positive_id(row["id"])
    entries = row["locations"]
    if not isinstance(entries, list):
        raise Rejected("server type locations rejected")
    found = []
    for entry in entries:
        if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                or not re.fullmatch(LOCATION_PATTERN, entry["name"]) or type(entry.get("available")) is not bool):
            raise Rejected("server type location entry rejected")
        if entry["name"] == location:
            found.append(entry)
    if len(found) > 1:
        raise Rejected("server type location listed twice")
    if not found:
        raise Rejected("server type not offered in location")
    if found[0]["available"] is not True:
        raise Rejected("server type not available now in location")
    deprecated = [what for what, source in (("server type", row), ("location", found[0]))
                  if source.get("deprecation") is not None]
    return {"serverType": server_type, "location": location, "serverTypeId": type_id, "deprecated": deprecated}


def require_restore_fields(backup):
    """Validate the state the replacement needs to restore and resume writes."""
    pvc = backup.get("pvc")
    uid = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"
    if (not isinstance(pvc, dict) or set(pvc) != {"nodeUid", "volume"}
            or not isinstance(pvc["nodeUid"], str) or not re.fullmatch(uid, pvc["nodeUid"])
            or not isinstance(pvc["volume"], str) or not re.fullmatch(r"pvc-[a-f0-9-]{36}", pvc["volume"])
            or type(backup.get("protocolAssertions")) is not int or backup["protocolAssertions"] != 200):
        raise Rejected("original volume or protocol witness rejected")
    replicas = backup.get("replicas")
    if not isinstance(replicas, list) or len(replicas) > 32:
        raise Rejected("deployment inventory rejected")
    seen = set()
    for row in replicas:
        if (not isinstance(row, list) or len(row) != 3
                or not all(isinstance(name, str) and re.fullmatch(r"[a-z0-9](?:[-.a-z0-9]{0,251}[a-z0-9])?", name)
                           for name in row[:2])
                or type(row[2]) is not int or not 0 <= row[2] <= 32 or tuple(row[:2]) in seen):
            raise Rejected("saved deployment rejected")
        seen.add(tuple(row[:2]))


def refuse_production_pair(directory):
    if any(os.path.lexists(directory / name) for name in (PRODUCTION_PAIR_STARTED, PRODUCTION_PAIR_PROOF)):
        raise Rejected("production pair operations require the trusted in-process adapter")


def require_retirement_scope(directory, manifest):
    """Require both originals and their recovery evidence before switching cohorts."""
    refuse_production_pair(directory)
    config, _ = reviewed_phase_input(directory, "original")
    if config["run"] != manifest["run"] or cohort_roles(config, "original") != ROLES:
        raise Rejected("retire-original requires the reviewed two-role cohort")
    backup = parse_json(read_private(directory / "backup-verified.json", 16384))
    original = parse_json(read_private(directory / "original-created.json", 16384))

    def pair(ids):
        return (isinstance(ids, list) and len(ids) == 2
                and all(type(i) is int and i > 0 for i in ids) and ids[0] != ids[1])

    def digest(value):
        return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)

    if (not isinstance(backup, dict) or not isinstance(original, dict)
            or set(original) != set(DELETION_ORDER) or original["firewalls"] != [] or original["ssh_keys"] != []
            or not pair(original["servers"]) or not pair(original["primary_ips"])
            or any(str(rid) in manifest["baseline"][kind] for kind, ids in original.items() for rid in ids)
            or not pair(backup.get("servers")) or backup["servers"] != sorted(original["servers"])
            or backup.get("run") != manifest["run"] or backup.get("phase") != "original"
            or backup.get("verified") is not True or backup.get("writersStopped") is not True
            or backup.get("idempotentBootstrap") is not True
            or not all(digest(backup.get(k)) for k in ("gatewaySignature", "relaySignature", "repositoryConfigSha256"))):
        raise Rejected("off-host backup receipt rejected")
    snapshots = backup.get("snapshots")
    inputs = backup.get("inputSha256")
    if (not isinstance(snapshots, dict) or set(snapshots) != {"gateway", "relay"}
            or not all(map(digest, snapshots.values())) or snapshots["gateway"] == snapshots["relay"]
            or not isinstance(inputs, dict) or set(inputs) != {
                "ca.pem", "app-cert.pem", "app-key.pem", "relay-cert.pem", "relay-key.pem", "repository-password"}
            or not all(map(digest, inputs.values()))):
        raise Rejected("off-host snapshot or escrow evidence rejected")
    require_restore_fields(backup)
    return original


def cleanup_locked(api, manifest, directory, phase, *, retiring=None, delay=10, now=time.time, now_ns=time.time_ns,
                   cancelled=None, note=None):
    """Consume approved original IDs or clean the entire lease, with its lock held."""
    if phase not in ("original", "final") or (phase == "original") != (retiring is not None):
        raise Rejected("cleanup phase and retirement scope disagree")
    if phase == "final" and not (directory / "closed.json").exists():
        write_private(directory / "closed.json", {"closedAt": int(now())})
    # Recorded numeric IDs survive a lost label or changed provider name.
    known = {kind: set() for kind in DELETION_ORDER}
    phases = ("foundation", "original", "replacement") if phase == "final" else ("original",)
    quiet_after = 0
    unresolved = []
    for cohort in phases:
        path = directory / f"{cohort}-created.json"
        if retiring is not None or path.exists():
            created = retiring if retiring is not None else json.loads(read_private(path, 16384))
            for kind, ids in created.items():
                known[kind].update(positive_id(rid) for rid in ids)
        elif (dispatch := directory / f"{cohort}-dispatched.json").exists():
            attempt = json.loads(read_private(dispatch, 1024))
            if attempt["run"] != manifest["run"]:
                raise Rejected("create journal rejected")
            # A failed apply may have lost its provider response. Allow the
            # bounded writer and an additional minute before counting absence.
            quiet_after = max(quiet_after, positive_id(attempt["dispatchedAt"]) + 300)
            unresolved.append(cohort)
    journal_phases = ("original", "final") if phase == "final" else ("original",)
    for journal_phase in journal_phases:
        for path in directory.glob(f"{journal_phase}-owned-*.json"):
            entry = json.loads(read_private(path, 1024))
            if retiring is not None and positive_id(entry["id"]) not in retiring[entry["kind"]]:
                raise Rejected("unexpected original identity in cleanup journal")
            known[entry["kind"]].add(positive_id(entry["id"]))

    def record_action(aid):
        path = directory / f"{phase}-action-{aid}.json"
        if not path.exists():
            write_private(path, {"id": aid})

    def record_owned(kind, rid):
        write_private(directory / f"{phase}-owned-{kind}-{rid}.json", {"kind": kind, "id": rid})

    def record_detach(result):
        write_private(directory / f"{phase}-detach-{now_ns()}.json", result)
        # Printing is the caller's: in the production pair this process's stdout is a protocol channel.
        if note is not None:
            note(f"Asked the provider to detach deleted server(s) {', '.join(map(str, result['servers']))} from "
                 f"firewall {result['firewall']}: HTTP {result['httpStatus']}.")

    pending = {positive_id(json.loads(read_private(path, 1024))["id"])
               for journal_phase in journal_phases for path in directory.glob(f"{journal_phase}-action-*.json")}
    receipt = clean(api, manifest, phase, known, deadline=time.monotonic() + CLEANUP_SECONDS, delay=delay,
                    pending=pending, record_action=record_action, record_owned=record_owned, record_detach=record_detach,
                    quiet_after=quiet_after, now=now, cancelled=cancelled)
    receipt["run"] = manifest["run"]
    receipt["unresolvedDispatches"] = unresolved
    write_private(directory / f"{phase}-absence-{now_ns()}.json", receipt)
    if unresolved:
        raise Rejected("provider dispatch remains unresolved")
    return receipt


def report(line):
    """A line for the transcript or journal; a reader that has gone must not stop the clean-up."""
    try:
        print(line, flush=True)
    except OSError:
        pass


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "retire-original", "cleanup", "availability"))
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--credential-file", required=True, type=Path)
    parser.add_argument("--run")
    parser.add_argument("--expires", type=int)
    parser.add_argument("--server-type", help="availability only")
    parser.add_argument("--location", help="availability only")
    return parser


def main():
    args = build_parser().parse_args()
    try:
        directory = private_directory(args.directory)
        token = read_private(args.credential_file, 4096).strip()
        if not re.fullmatch(rb"[A-Za-z0-9_-]{16,256}", token):
            raise Rejected("credential format rejected")
        digest = hashlib.sha256(token).hexdigest()
        api = Api(token.decode("ascii"))
        if args.action == "availability":
            # Read-only: GET listings only, no lock file, no manifest, nothing written.
            if args.server_type is None or args.location is None:
                raise Rejected("availability needs --server-type and --location")
            try:
                found = availability(api, args.server_type, args.location)
            except Rejected as refusal:
                # Fixed refusal texts from availability(); a provider refusal adds only the HTTP status and a pattern-checked error code.
                print(f"Availability check refused: {refusal}.", file=sys.stderr)
                return 1
            print(f"Server type {found['serverType']} available in {found['location']}.")
            for what in found["deprecated"]:
                print(f"Note: the provider marks the {what} as deprecated.")
            return 0
        manifest_path = directory / "lease.json"
        with os.fdopen(os.open(directory / "lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action == "prepare":
                if args.run is None or args.expires is None or not time.time() + 300 < args.expires <= time.time() + 21600:
                    raise Rejected("lease expiration rejected")
                inventory = api.inventory()
                baseline = baseline_from(inventory)
                owned, collisions = select_owned(args.run, baseline, inventory, "final")
                if collisions or any(owned.values()):
                    raise Rejected("lease identities already exist")
                write_private(manifest_path, {"schema": 1, "run": args.run, "expires": args.expires,
                                              "credentialSha256": digest, "baseline": baseline})
                print("Cloud rehearsal baseline prepared.")
                return
            manifest = json.loads(read_private(manifest_path, 4 * 1024 * 1024))
            if manifest["schema"] != 1 or manifest["credentialSha256"] != digest:
                raise Rejected("credential does not match the lease")
            phase = "original" if args.action == "retire-original" else "final"
            retiring = require_retirement_scope(directory, manifest) if phase == "original" else None
            cleanup_locked(api, manifest, directory, phase, retiring=retiring, note=report)
            print("Cloud rehearsal cleanup verified.")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as problem:
        # Only this tool's own refusal texts are shown; anything else may carry input or provider data.
        reason = f" Refused: {problem}." if isinstance(problem, (Rejected, Retryable)) else ""
        print(f"Cloud rehearsal lease or cleanup failed.{reason} Inspect the protected run state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
