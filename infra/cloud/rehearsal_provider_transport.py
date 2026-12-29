"""Bounded Hetzner and Pulumi transport for the trusted production pair adapter."""

import hashlib
import hmac
import json
import math
import os
import pwd
from pathlib import Path
import re
import resource
import select
import signal
import subprocess
import threading
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_pair_guard as guard
from rehearsal_lease_driver import Runner


REQUEST_SECONDS = 20
INVENTORY_SECONDS = 75
HTTP_REAP_SECONDS = 2
PULUMI_STOP_ALLOWANCE = 25  # Runner.stop reserves TERM, KILL, and group checks.
WRITER_SECONDS = 230
JOURNAL_SECONDS = 8
OUTPUT_SECONDS = 15
MIN_UPDATE_SECONDS = 45
UNIT_QUERY_SECONDS = 15  # rehearsal_timer.read_properties
LOCAL_CHECK_SECONDS = 5  # artifact scans and local validation, shared across both commands
AFTER_UPDATE = (UNIT_QUERY_SECONDS + LOCAL_CHECK_SECONDS + OUTPUT_SECONDS + PULUMI_STOP_ALLOWANCE
                + INVENTORY_SECONDS + HTTP_REAP_SECONDS)
POLL_SECONDS = 0.1
TOKEN_RE = re.compile(rb"[A-Za-z0-9_-]{16,256}")
DIGEST_RE = re.compile(r"[a-f0-9]{64}")


def require(condition, message):
    if not condition:
        raise lease.Rejected(message)


def read_pipe(fd, poll, deadline, cancelled, limit):
    """Read only bounded in-memory output, checking the deadline during slow writes."""
    data = bytearray()
    os.set_blocking(fd, False)
    eof = False
    while True:
        if cancelled():
            raise InterruptedError
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        if eof:
            if poll() is not None:
                return bytes(data)
            time.sleep(min(remaining, POLL_SECONDS))
        elif select.select([fd], [], [], min(remaining, POLL_SECONDS))[0]:
            chunk = os.read(fd, min(65536, limit + 1 - len(data)))
            data.extend(chunk)
            require(len(data) <= limit, "provider child output exceeded its limit")
            eof = not chunk


def api_worker(fd, token, method, args):
    try:
        with open(os.devnull, "rb+") as null:
            for stream in (0, 1, 2):
                os.dup2(null.fileno(), stream)
        api = lease.Api(token.decode("ascii"))
        payload = json.dumps(getattr(api, method)(*args), separators=(",", ":"), allow_nan=False).encode()
        if token in payload or len(payload) >= apply.PULUMI_OUTPUT_LIMIT:
            payload = b"!"
        else:
            payload = b"+" + payload
    except lease.Retryable:
        payload = b"r"
    except BaseException:
        payload = b"!"
    try:
        remaining = memoryview(payload)
        while remaining:
            remaining = remaining[os.write(fd, remaining):]
    except OSError:
        pass
    finally:
        os._exit(0)


class ProviderTransport:
    """One credential and one bounded operation. The caller holds the lease lock for writes."""

    def __init__(self, directory, credential_file, credential_sha256, *, pulumi_binary, tool_path,
                 deadline, cancelled, runner=None):
        self.directory = lease.private_directory(Path(directory))
        lease.expected_names(self.directory.name)
        require(self.directory.resolve() == self.directory, "provider transport run directory rejected")
        self.credential_file = Path(credential_file)
        require(self.credential_file.is_absolute() and isinstance(credential_sha256, str)
                and DIGEST_RE.fullmatch(credential_sha256), "provider credential review rejected")
        self._approved = credential_sha256
        binary = Path(pulumi_binary)
        require(binary.is_absolute() and binary.is_file() and os.access(binary, os.X_OK)
                and isinstance(tool_path, str) and all(Path(entry).is_absolute() for entry in tool_path.split(os.pathsep)),
                "provider transport tools rejected")
        self.pulumi_binary = binary.resolve()
        self.tool_path = tool_path
        require(math.isfinite(deadline) and callable(cancelled), "provider transport deadline rejected")
        self.deadline = deadline
        self.cancelled = cancelled
        self.runner = runner or Runner()
        self._api_pid = None
        self._api_status = 0
        self._writer = None

    def bind_writer(self, phase, action):
        require(self._writer is None and action in ("preview", "create"), "writer already bound or action rejected")
        unit = guard.verify_writer_identity(self.directory.name, phase, "apply" if action == "create" else "preview",
                                            user=pwd.getpwuid(os.getuid()).pw_name)
        stamp = guard.timer.read_property(unit, "ExecMainStartTimestampMonotonic")
        require(isinstance(stamp, str) and re.fullmatch(r"[1-9][0-9]{0,19}", stamp),
                "writer start clock unavailable")
        started = int(stamp) / 1_000_000
        require(started <= time.monotonic(), "writer start clock is in the future")
        self.deadline = min(self.deadline, started + WRITER_SECONDS - JOURNAL_SECONDS)
        self._window(1, PULUMI_STOP_ALLOWANCE)
        self._writer = (phase, action)

    def check_create_budget(self, phase):
        require(self._writer == (phase, "create"), "create requires the bound writer")
        self._window(1, MIN_UPDATE_SECONDS + PULUMI_STOP_ALLOWANCE + AFTER_UPDATE)

    def _credential(self):
        require(resource.getrlimit(resource.RLIMIT_CORE)[0] == 0, "provider credentials require core dumps disabled")
        try:
            token = lease.read_private(self.credential_file, 4096).strip()
        except (OSError, ValueError):
            raise lease.Rejected("approved provider credential could not be read") from None
        require(TOKEN_RE.fullmatch(token) and hmac.compare_digest(hashlib.sha256(token).hexdigest(), self._approved),
                "provider credential differs from its approval")
        return token

    @property
    def credential_sha256(self):
        self._credential()
        return self._approved

    def _window(self, seconds, reserve):
        if self.cancelled():
            raise InterruptedError
        now = time.monotonic()
        cutoff = min(now + seconds, self.deadline - reserve)
        require(cutoff > now, "provider transport deadline reached")
        return cutoff

    def _poll_api(self):
        if self._api_pid is not None:
            pid, status = os.waitpid(self._api_pid, os.WNOHANG)
            if pid:
                self._api_pid = None
                self._api_status = os.waitstatus_to_exitcode(status)
        return self._api_status

    def _stop_api(self):
        if self._poll_api() is not None:
            return
        try:
            os.kill(self._api_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + HTTP_REAP_SECONDS
        while self._poll_api() is None:
            require(time.monotonic() < deadline, "provider request child could not be reaped")
            time.sleep(0.01)

    def _api(self, method, args, seconds):
        cutoff = self._window(seconds, HTTP_REAP_SECONDS)
        require(self._api_pid is None and threading.active_count() == 1
                and threading.current_thread() is threading.main_thread(), "provider request requires a single caller")
        token = self._credential()
        read, write = os.pipe()
        try:
            pid = os.fork()
            if pid == 0:
                os.close(read)
                api_worker(write, token, method, args)
            self._api_pid = pid
            self._api_status = None
        except OSError:
            os.close(read)
            raise lease.Rejected("provider request child could not start") from None
        finally:
            os.close(write)
        try:
            data = read_pipe(read, self._poll_api, cutoff, self.cancelled, apply.PULUMI_OUTPUT_LIMIT)
        except TimeoutError:
            raise lease.Retryable("provider request exceeded its deadline") from None
        finally:
            os.close(read)
            self._stop_api()
        require(self._api_status == 0, "provider request child returned unsuccessfully")
        if data == b"r":
            raise lease.Retryable("provider request retryable")
        require(data.startswith(b"+") and token not in data, "provider response rejected")
        return lease.parse_json(data[1:])

    def inventory(self):
        return self._api("inventory", (), INVENTORY_SECONDS)

    def get(self, kind, rid):
        require(kind in lease.DELETION_ORDER, "provider resource kind rejected")
        return self._api("get", (kind, lease.positive_id(rid)), REQUEST_SECONDS)

    def delete(self, kind, rid):
        require(kind in lease.DELETION_ORDER, "provider resource kind rejected")
        return self._api("delete", (kind, lease.positive_id(rid)), REQUEST_SECONDS)

    def detach(self, firewall_id, server_ids):
        args = (lease.positive_id(firewall_id), [lease.positive_id(sid) for sid in server_ids])
        try:
            return self._api("detach", args, REQUEST_SECONDS)
        except lease.Retryable:  # it may have been sent: it counts as asked, and is recorded as unanswered
            return {"httpStatus": None, "response": "", "actions": []}

    def action_status(self, aid):
        return self._api("action_status", (lease.positive_id(aid),), REQUEST_SECONDS)

    def _pulumi_scope(self, project, env, args, output, failure_receipt, targets, needles):
        require(project == self.directory / "project/rehearsal-create", "Pulumi project scope rejected")
        require(len(args) >= 4 and args[0] in ("stack", "preview", "up"), "Pulumi command scope rejected")
        if args[:2] == ["stack", "init"]:
            phase = args[2]
        else:
            require(args.count("--stack") == 1 and args.index("--stack") + 1 < len(args), "Pulumi stack scope rejected")
            phase = args[args.index("--stack") + 1]
        require(phase in apply.PHASES, "Pulumi phase scope rejected")
        stage = self.directory / phase
        for path in (project, stage, stage / "backend", stage / "pulumi-home"):
            require(lease.private_directory(path) == path.resolve(), "Pulumi private stage scope rejected")
        scope = apply.phase_targets(phase, self.directory.name)
        plan = str(stage / "plan.json")
        fixed = ["--stack", phase, "--non-interactive", "--suppress-outputs", "--suppress-permalink",
                 *(flag for urn in scope for flag in ("--target", urn))]
        if args[0] == "preview":
            expected = ["preview", *fixed, "--json", "--show-secrets=false", "--save-plan", plan]
        elif args[0] == "up":
            expected = ["up", *fixed, "--yes", "--skip-preview", *([] if needles else ["--json"]),
                        "--show-secrets=false", "--plan", plan]
        elif args[1] == "init":
            expected = ["stack", "init", phase, "--non-interactive"]
        else:
            expected = ["stack", "output", "owned", "--stack", phase, "--json", "--non-interactive"]
        create = args[0] == "up"
        action = "create" if create or args[1] == "output" else "preview"
        require(args == expected and output is (args[0] == "preview" or args[1] == "output")
                and (failure_receipt, targets) == (
                    (self.directory / f"{phase}-apply-failure.json", scope) if create else (None, ())),
                "Pulumi command does not match the scoped lease operation")
        scoped_env = {"PULUMI_EXPERIMENTAL": "true", "PULUMI_HOME": str(stage / "pulumi-home"),
                      "PULUMI_BACKEND_URL": (stage / "backend").as_uri(), "PULUMI_SKIP_UPDATE_CHECK": "true",
                      "PULUMI_CONFIG_PASSPHRASE": apply.read_json(stage / "passphrase.json")["value"],
                      "TERRACE_REHEARSAL_INPUT": str(self.directory / f"{phase}-input.json")}
        require(set(env) <= {*scoped_env, "PATH", "HOME", "USER", "LOGNAME"}
                and all(env.get(name) == value for name, value in scoped_env.items()),
                "Pulumi environment differs from its isolated lease stage")
        scoped_env.update({name: env[name] for name in ("HOME", "USER", "LOGNAME") if name in env})
        scoped_env.update(PATH=self.tool_path, LC_ALL="C", PULUMI_DISABLE_TELEMETRY="true")
        return phase, action, stage, scoped_env

    def _pulumi_child(self, project, args, env, seconds, dispatch):
        reserve = PULUMI_STOP_ALLOWANCE
        if args[0] == "up":
            reserve += AFTER_UPDATE
            # All scope, unit and credential reads must finish before the durable dispatch.
            require(callable(dispatch), "update requires a dispatch journal")
            self._window(1, MIN_UPDATE_SECONDS + reserve)
            dispatch()
        elif args[:2] == ["stack", "output"]:
            reserve += INVENTORY_SECONDS + HTTP_REAP_SECONDS
        cutoff = self._window(seconds, reserve)
        try:
            process = subprocess.Popen([str(self.pulumi_binary), *args], cwd=project, env=env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       start_new_session=True, umask=0o077)
        except OSError:
            raise lease.Rejected("Pulumi child could not start") from None
        try:
            try:
                data = read_pipe(process.stdout.fileno(), process.poll, cutoff, self.cancelled,
                                 apply.PULUMI_OUTPUT_LIMIT)
            except TimeoutError:
                raise lease.Rejected("Pulumi child exceeded its deadline") from None
        finally:
            try:
                if not self.runner.stop(process, 5):
                    self.runner.leftovers.append(process)
                    raise lease.Rejected("Pulumi child group could not be verified stopped")
            finally:
                process.stdout.close()
        return process.returncode, data

    def pulumi(self, project, env, args, *, seconds, output=False, failure_receipt=None, targets=(),
               needles=(), dispatch=None):
        require(type(seconds) in (int, float) and 0 < seconds <= 170, "Pulumi command bound rejected")
        self._window(seconds, PULUMI_STOP_ALLOWANCE + UNIT_QUERY_SECONDS)
        require(dispatch is None or args[:1] == ["up"], "unexpected dispatch journal")
        phase, action, stage, child_env = self._pulumi_scope(project, env, args, output, failure_receipt, targets, needles)
        require(self._writer == (phase, action), "Pulumi scope differs from the bound writer")
        apply.require_run_unit(self.directory.name, phase, action)
        token = self._credential()
        if args[0] in ("preview", "up"):
            child_env["HCLOUD_TOKEN"] = token.decode("ascii")
        try:
            code, data = self._pulumi_child(project, args, child_env, seconds, dispatch)
        finally:
            child_env.pop("HCLOUD_TOKEN", None)
            apply.check_pulumi_artifacts(stage, (token,))
            for path in (stage / "plan.json", project / f"Pulumi.{phase}.yaml"):
                if os.path.lexists(path):
                    apply.reject_plaintext(lease.read_private(path, apply.PULUMI_OUTPUT_LIMIT), (token,))
        apply.reject_plaintext(data, (token, *needles))
        if code:
            if failure_receipt is not None:
                evidence = apply.failed_update(data, targets, code)
                if needles:
                    evidence["unscopedProviderCodes"] = sorted(set(apply.PROVIDER_ERROR_CODES.findall(
                        data.decode("utf-8", errors="replace"))))
                lease.write_private(failure_receipt, evidence)
            raise lease.Rejected("Pulumi command failed")
        if output:
            return lease.parse_json(data)
