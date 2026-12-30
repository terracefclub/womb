"""Create, update, expire and destroy pull-request sandboxes on one host.

Each sandbox is a NixOS container `pr-N` started from a prebuilt system closure
(platform/website-sandbox.nix). See docs/website-environments.md. Prints names,
revisions and times only, never a credential.
"""
import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import sandbox_build

NAME = re.compile(r"pr-[1-9][0-9]{0,5}\Z")
RUN = "/run/current-system/sw/bin/"


class Refused(Exception):
    """An expected refusal with a message for the operator."""
    status = 3


class Full(Refused):
    """No free slot. Its own status, so CI can fall back to its own machine."""
    status = 4


class Sandboxes:
    def __init__(self, settings, root="/", run=None, now=time.time):
        self.settings = settings
        self.root = Path(root)
        self.now = now
        self.run = run or self._run
        self.state = self.path("var/lib/terrace-sandboxes/state")
        self.routes = self.path("var/lib/terrace-sandboxes/routes")
        self.containers = self.path("var/lib/nixos-containers")

    def path(self, relative):
        return self.root / relative

    @staticmethod
    def _run(*command, check=True, timeout=1200):
        # Some run inside a sandbox: no terminal, input or environment of the caller's goes with them, and their output may be
        # anything at all.
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                env={"PATH": os.environ["PATH"]}, start_new_session=True, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f"{Path(command[0]).name} {' '.join(command[1:3])} failed: {result.stdout.strip()[-400:]}")
        return result

    @contextlib.contextmanager
    def lock(self, name, wait=True):
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Lock files are never unlinked: removing one would let two holders in.
        with open(self.path("var/lib/terrace-sandboxes") / f".{name}.lock", "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True

    def files(self, name):
        """Every path a sandbox can leave on the host."""
        return {
            "container": self.containers / name,
            "configuration": self.path(f"etc/nixos-containers/{name}.conf"),
            "unit settings": self.path(f"run/systemd/system/container@{name}.service.d"),
            "route": self.routes / f"{name}.conf",
            "activity route": self.routes / f"{name}.activity",
            "activity": self.path(f"var/log/nginx/sandbox-{name}.log"),
            "root": self.path(f"nix/var/nix/gcroots/terrace-sandboxes/{name}"),
            "profile": self.path(f"nix/var/nix/profiles/per-container/{name}"),
            "container root": self.path(f"nix/var/nix/gcroots/per-container/{name}"),
            "state": self.state / f"{name}.json",
        }

    def read(self, name):
        try:
            return json.loads((self.state / f"{name}.json").read_text())
        except (FileNotFoundError, ValueError):
            return None

    def write(self, name, record):
        temporary = self.state / f".{name}.json.new"
        temporary.write_text(json.dumps(record, sort_keys=True))
        temporary.replace(self.state / f"{name}.json")

    def known(self):
        """Names with any trace on this host, so an interrupted create or destroy is still found."""
        found = set()
        for path in self.files("pr-1").values():
            prefix, suffix = path.name.split("pr-1")
            for entry in path.parent.glob(f"{prefix}pr-*{suffix}"):
                name = entry.name[len(prefix):len(entry.name) - len(suffix)]
                if NAME.match(name):
                    found.add(name)
        return sorted(found, key=lambda name: int(name[3:]))

    def last_activity(self, name, record):
        times = [record["created"]]
        for log in [self.files(name)["activity"], *self.rotated(name)]:
            with contextlib.suppress(FileNotFoundError):
                times.append(log.stat().st_mtime)
        return max(times)

    def expired(self, name):
        """The reason this sandbox must go, or None."""
        record = self.read(name)
        if record is None:
            return "unknown"
        age = self.now() - record["created"]
        if record["status"] != "ready":
            return "creation did not finish" if age > self.settings["createSeconds"] else None
        if age > self.settings["maxAgeSeconds"]:
            return "too old"
        if self.now() - self.last_activity(name, record) > self.settings["idleSeconds"]:
            return "idle"
        if self.run("systemctl", "is-active", "--quiet", f"container@{name}.service", check=False).returncode:
            return "not running"
        return None

    def manifest(self, pull_request, system):
        if not re.fullmatch(r"/nix/store/[a-z0-9]{32}-[A-Za-z0-9.+_-]+", system):
            raise Refused("The system must be a Nix store path.")
        try:
            manifest = json.loads(self.path(system.lstrip("/") + "/terrace-sandbox.json").read_text())
        except (FileNotFoundError, ValueError):
            raise Refused("That system is not a sandbox build.") from None
        domain = self.settings["sandboxDomain"]
        names = [f"{prefix}pr-{pull_request}.{domain}" for prefix in ("", "cms-", "id-")]
        if manifest.get("pullRequest") != pull_request or sorted(manifest["hostnames"].values()) != sorted(names):
            raise Refused(f"That system was not built for pull request {pull_request} on {domain}.")
        return manifest

    def create(self, pull_request, system):
        """Create, or replace from scratch, the sandbox of one pull request. `system` may be a function that builds it."""
        name = f"pr-{pull_request}"
        # Held from the start, the build included: a destroy that arrives while this runs waits, then removes the result.
        with self.lock(name):
            try:
                self.reap()
            except RuntimeError as error:
                # A stuck sandbox keeps its slot; it must not block the others.
                print(f"Warning: {error}", file=sys.stderr)
            if callable(system):
                # Before an expensive build, and again below, where the slot is taken.
                self.others(name)
                system = system()
            manifest = self.manifest(pull_request, system)
            if name in self.known():
                self.remove(name)
            with self.lock("slots"):
                records = self.others(name)
                used = {record["slot"] for record in records if record}
                slot = next(slot for slot in range(1, self.settings["max"] + 1) if slot not in used)
                self.write(name, {"slot": slot, "created": self.now(), "status": "creating", "system": system,
                                  "revision": manifest["revision"], "hostnames": manifest["hostnames"]})
            try:
                self.start(name, slot, system, manifest["hostnames"])
                self.write(name, {**self.read(name), "status": "ready"})
            except BaseException:
                self.remove(name)
                raise
        return self.describe(name)

    def others(self, name):
        """The records of all other sandboxes, provided they leave a slot free."""
        records = [self.read(other) for other in self.known() if other != name]
        if len(records) >= self.settings["max"]:
            raise Full(f"All {self.settings['max']} sandboxes are in use. Close a pull request or destroy one.")
        return records

    def copy_certificate(self, name):
        """Every step is relative to an open directory and follows no link: a sandbox's root may have planted one."""
        directory = os.open(self.files(name)["container"], os.O_RDONLY | os.O_DIRECTORY)
        # The sandbox's root on disk: nspawn may have shifted its tree to the sandbox's own range.
        owner = os.fstat(directory)
        try:
            for part in ("var", "lib", "terrace-environment", "tls"):
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700 if part in ("terrace-environment", "tls") else 0o755, dir_fd=directory)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                os.close(directory)
                directory = child
            for source in sorted(Path(self.settings["tlsDirectory"]).glob("*.pem")):
                temporary = f".{source.name}.new"
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=directory)
                with os.fdopen(descriptor, "wb") as target:
                    os.fchown(target.fileno(), owner.st_uid, owner.st_gid)
                    target.write(source.read_bytes())
                os.replace(temporary, source.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.close(directory)

    def inside(self, name, *command, environment=(), proof=None):
        """Run a command as a unit of the sandbox's own systemd: in its cgroup, and so under its memory limit.

        `nixos-container run` only enters the namespaces; the process stays in the caller's cgroup.
        A sandbox that shuts down ends its units cleanly, so success is the command's own last words, `proof`.
        """
        result = self.run("systemd-run", f"--machine={name}", "--quiet", "--pipe", "--wait", "--collect", "--property=RuntimeMaxSec=1200",
                          *(f"--setenv={entry}" for entry in environment), "--", *command)
        if proof and proof not in result.stdout:
            raise RuntimeError(f"{command[0].rsplit('/', 1)[-1]} in {name} did not finish.")
        return result

    def certificates(self):
        """Give every running sandbox the renewed wildcard certificate. One failure does not stop the others."""
        failed = []
        for name in self.known():
            with self.lock(name):
                if (self.read(name) or {}).get("status") != "ready":
                    continue
                try:
                    self.copy_certificate(name)
                    self.inside(name, RUN + "systemctl", "try-reload-or-restart", "nginx.service")
                except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                    failed.append(str(error))
        if failed:
            raise RuntimeError(" ".join(failed))

    def start(self, name, slot, system, hostnames):
        files = self.files(name)
        network = f"10.231.{100 + slot}"
        files["container"].mkdir(parents=True, mode=0o755)
        files["container"].chmod(0o755)  # whatever the caller's umask
        self.copy_certificate(name)
        files["root"].parent.mkdir(parents=True, exist_ok=True)
        files["root"].symlink_to(system)
        files["configuration"].parent.mkdir(parents=True, exist_ok=True)
        files["configuration"].write_text(
            f"SYSTEM_PATH={system}\nPRIVATE_NETWORK=1\nHOST_ADDRESS={network}.1\nLOCAL_ADDRESS={network}.2\n"
            # A user namespace of its own, so that root in the sandbox is nobody on this host. Passed to nspawn here, not as
            # PRIVATE_USERS: that also asks for idmapped store mounts, which a shared or overlaid store does not support.
            # Its files are shifted on disk too, so it can leave no file that is root's on this host.
            "EXTRA_NSPAWN_FLAGS='--private-users=pick --private-users-ownership=chown --inaccessible=/nix/var/nix/daemon-socket/socket'\n")
        # A restart would run the host's preparation, as root, over a tree this sandbox's root has had. One that stops, a
        # reboot from inside included, stays stopped and the reaper removes it.
        files["unit settings"].mkdir(parents=True, exist_ok=True)
        (files["unit settings"] / "sandbox.conf").write_text("[Service]\nRestart=no\nRestartForceExitStatus=\n")
        self.run("systemctl", "daemon-reload")
        self.run("systemctl", "start", f"container@{name}.service")
        self.inside(name, RUN + "terrace-environment-release", proof="Released ")
        self.routes.mkdir(parents=True, exist_ok=True)
        files["route"].write_text("".join(f"{host} {network}.2:443;\n" for host in sorted(hostnames.values())))
        files["activity route"].write_text("".join(f"{host} {name};\n" for host in sorted(hostnames.values())))
        self.run("systemctl", "reload", "nginx.service")
        # The reload returns while old workers, which do not know these names, still accept connections.
        for host in hostnames.values():
            self.run("curl", "--silent", "--show-error", "--insecure", "--output", "/dev/null", "--max-time", "20", "--retry", "20",
                     "--retry-delay", "1", "--retry-all-errors", "--connect-to", f"{host}:443:127.0.0.1:443", f"https://{host}/")

    def remove(self, name):
        """Destroy every trace. Safe to repeat; fails if anything is left."""
        if not NAME.match(name):
            raise Refused("Not a sandbox name.")
        files = self.files(name)
        routed = files["route"].exists() or files["activity route"].exists()
        files["route"].unlink(missing_ok=True)
        files["activity route"].unlink(missing_ok=True)
        if routed:
            self.run("systemctl", "reload", "nginx.service", check=False)
        unit = f"container@{name}.service"
        self.run("systemctl", "stop", unit, check=False)
        if self.active(unit):
            self.run("systemctl", "kill", "--signal=KILL", unit, check=False)
            self.run("systemctl", "stop", unit, check=False)
            if self.active(unit):
                # Keep the record, so the cap still counts it and the timer tries again.
                raise RuntimeError(f"{name} is still running.")
        self.run("systemctl", "reset-failed", f"container@{name}.service", check=False)
        container = files["container"]
        if container.exists():
            machine = self.machine_id(container)
            if machine:
                journal = self.path(f"var/log/journal/{machine}")
                if journal.is_symlink():
                    journal.unlink()
            # systemd marks this directory immutable.
            self.run("chattr", "-i", str(container / "var/empty"), check=False)
        # State goes last, so an interrupted removal is still seen and retried.
        for path in files.values():
            if path.is_dir() and not path.is_symlink():
                # Not shutil.rmtree: the sandbox's root may have nested directories deeper than it can walk.
                self.run("rm", "-rf", "--one-file-system", "--", str(path))
            else:
                path.unlink(missing_ok=True)
        for rotated in self.rotated(name):
            rotated.unlink(missing_ok=True)
        left = self.residue(name)
        if left:
            raise RuntimeError(f"{name} was not fully removed: {', '.join(left)}.")

    @staticmethod
    def machine_id(container):
        """The sandbox's machine ID, or None. Its root may have left anything there: a link, a pipe, an endless file."""
        descriptor = None
        try:
            descriptor = os.open(container, os.O_RDONLY | os.O_DIRECTORY)
            for part in ("etc", "machine-id"):
                child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            machine = os.read(descriptor, 64).strip()
        except OSError:
            return None
        finally:
            if descriptor is not None:
                os.close(descriptor)
        return machine.decode() if re.fullmatch(rb"[0-9a-f]{32}", machine) else None

    def active(self, unit):
        # A unit that is still stopping counts as running.
        return self.run("systemctl", "show", "--property=ActiveState", "--value", unit).stdout.strip() not in ("inactive", "failed")

    def rotated(self, name):
        return sorted(self.path("var/log/nginx").glob(f"sandbox-{name}.log?*"))

    def residue(self, name):
        left = [kind for kind, path in self.files(name).items() if path.exists() or path.is_symlink()]
        left += ["rotated activity"] if self.rotated(name) else []
        if self.active(f"container@{name}.service"):
            left.append("running container")
        if self.run("ip", "link", "show", f"ve-{name}", check=False).returncode == 0:
            left.append("network interface")
        return left

    def check(self, pull_request):
        """The synthetic sign-in, role and publication checks, inside the sandbox."""
        name = f"pr-{pull_request}"
        if (self.read(name) or {}).get("status") != "ready":
            raise Refused(f"{name} is not running.")
        # A new phase each time, so its synthetic event never collides with an earlier check.
        return self.inside(name, RUN + "terrace-environment-protocol", "test",
                           environment=[f"TERRACE_SYNTHETIC_PHASE=-{int(self.now())}"],
                           proof="protocol checks passed:").stdout.strip()

    def destroy(self, pull_request):
        name = f"pr-{pull_request}"
        with self.lock(name):
            existed = name in self.known()
            self.remove(name)
        return existed

    def reap(self):
        """Destroy expired, interrupted and unknown sandboxes. One failure does not stop the others."""
        removed, failed = [], []
        for name in self.known():
            with self.lock(name, wait=False) as held:
                reason = self.expired(name) if held else None
                if reason is None:
                    continue
                try:
                    self.remove(name)
                    removed.append((name, reason))
                except Exception as error:
                    failed.append(str(error))
        for name, reason in removed:
            print(f"Destroyed {name}: {reason}.", file=sys.stderr)
        if failed:
            raise RuntimeError(" ".join(failed))
        return removed

    def describe(self, name):
        record = self.read(name)
        activity = self.last_activity(name, record)
        return {"name": name, "status": record["status"], "revision": record["revision"], "hostnames": record["hostnames"],
                "expires": int(min(record["created"] + self.settings["maxAgeSeconds"], activity + self.settings["idleSeconds"]))}


# The whole vocabulary of a CI key. No path, build or option can be named.
REQUEST = re.compile(r"(?:(create) ([1-9][0-9]{0,5}) ([0-9a-f]{40})|(check|destroy) ([1-9][0-9]{0,5}))\Z")


def request(text):
    match = REQUEST.match(text)
    if not match:
        raise Refused("This key can only `create PULL_REQUEST REVISION`, `check PULL_REQUEST` and `destroy PULL_REQUEST`.")
    return [word for word in match.groups() if word]


def gate(command):
    """The forced command of a CI key, as an unprivileged account. Returns the one privileged program it may start."""
    prefix = "terrace-sandbox-request "
    if not (command or "").startswith(prefix):
        raise Refused("This key can only send terrace-sandbox-request.")
    return ["/run/wrappers/bin/sudo", "-n", "--", RUN + "terrace-sandbox-request", *request(command[len(prefix):])]


def receive(stream, directory, limits):
    """Write an upload's files: one JSON line with every expected name and its size, then the contents in that order."""
    header = stream.readline(4097)
    try:
        sizes = json.loads(header) if header.endswith(b"\n") else None
    except ValueError:
        sizes = None
    if not isinstance(sizes, dict) or list(sizes) != list(limits):
        raise Refused("The upload does not have exactly the expected files.")
    for name, limit in limits.items():
        if type(sizes[name]) is not int or not 0 < sizes[name] <= limit:
            raise Refused(f"{name} is empty or larger than {limit} bytes.")
    # The names are this host's own (sandboxes.nix), so no uploaded text ever becomes a path.
    for name in limits:
        path = Path(directory) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "xb") as file:
            left = sizes[name]
            while left:
                block = stream.read(min(left, 1024 * 1024))
                if not block:
                    raise Refused("The upload ended early.")
                file.write(block)
                left -= len(block)
    if stream.read(1):
        raise Refused("The upload is longer than announced.")


def compose(settings, pull_request, revision, private_ca, stream):
    """Build one pull request's system from an upload. Runs without privileges, in a transient unit (build)."""
    with tempfile.TemporaryDirectory() as directory:
        receive(stream, directory, settings["uploads"])
        web, cms = (Path(directory) / name for name in ("web.tar.gz", "cms.tar.gz"))
        pin = sandbox_build.compute_pin(web, cms)
        if pin["revision"] != revision:
            raise Refused(f"These archives were built from {pin['revision']}, not {revision}.")
        return sandbox_build.system(settings["platform"], pull_request, web, cms, directory, private_ca, settings["sandboxDomain"],
                                    pin, nixpkgs=settings["nixpkgs"])


def build(sandboxes, pull_request, revision):
    """Compose in a throwaway account that can reach nothing but its own temporary files and the Nix daemon."""
    private_ca = (Path(sandboxes.settings["tlsDirectory"]) / "ca.pem").exists()
    properties = {"DynamicUser": "yes", "PrivateTmp": "yes", "ProtectHome": "yes", "ProtectSystem": "strict", "PrivateDevices": "yes",
                  "NoNewPrivileges": "yes", "CapabilityBoundingSet": "", "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6",
                  "InaccessiblePaths": "-/var/lib/terrace-sandboxes -/var/lib/nixos-containers", "MemoryMax": "6G", "RuntimeMaxSec": "2400"}
    # One at a time: evaluation is the most memory this host ever needs.
    with sandboxes.lock("compose"):
        result = subprocess.run(["systemd-run", "--quiet", "--pipe", "--wait", "--collect", "--setenv=HOME=/tmp",
                                 *(f"--property={name}={value}" for name, value in properties.items()), "--",
                                 RUN + "terrace-sandbox", "compose", str(pull_request), revision, json.dumps(private_ca)],
                                stdout=subprocess.PIPE, text=True, timeout=2700)
    if result.returncode == Refused.status:
        raise Refused("The upload was not accepted.")
    if result.returncode:
        raise RuntimeError(f"building the sandbox failed with status {result.returncode}")
    return result.stdout.strip()


def main(arguments):
    settings = json.loads(Path(os.environ["TERRACE_SANDBOX_SETTINGS"]).read_text())
    sandboxes = Sandboxes(settings)
    revision = None
    try:
        if arguments == ["gate"]:
            command = gate(os.environ.get("SSH_ORIGINAL_COMMAND"))
            os.execv(command[0], command)
        if arguments[:1] == ["compose"] and len(arguments) == 4:
            request(" ".join(["create", *arguments[1:3]]))
            print(compose(settings, int(arguments[1]), arguments[2], json.loads(arguments[3]), sys.stdin.buffer))
            return 0
        if arguments[:1] == ["request"]:
            arguments = request(" ".join(arguments[1:]))
            if arguments[0] == "create":
                revision = arguments.pop()
                arguments.append(lambda: build(sandboxes, arguments[1], revision))
    except Refused as refusal:
        print(f"Refused: {refusal}", file=sys.stderr)
        return refusal.status
    except (sandbox_build.Failure, OSError, subprocess.SubprocessError) as error:
        print(f"Failed: {error}", file=sys.stderr)
        return Refused.status if isinstance(error, sandbox_build.Failure) and error.status is None else 1
    action, values = (arguments[0] if arguments else ""), arguments[1:]
    counts = {"create": 2, "check": 1, "destroy": 1, "reap": 0, "certificates": 0, "list": 0}
    if len(values) != counts.get(action, -1) or (values and not re.fullmatch(r"[1-9][0-9]{0,5}", values[0])):
        print("usage: terrace-sandbox create PULL_REQUEST SYSTEM | check PULL_REQUEST | destroy PULL_REQUEST | certificates | list | reap", file=sys.stderr)
        return 2
    try:
        if action == "create":
            print(json.dumps(sandboxes.create(int(values[0]), values[1])))
        elif action == "check":
            print(sandboxes.check(int(values[0])))
        elif action == "destroy":
            print("Destroyed." if sandboxes.destroy(int(values[0])) else "Nothing to destroy.")
        elif action == "reap":
            sandboxes.reap()
        elif action == "certificates":
            sandboxes.certificates()
        else:
            for name in sandboxes.known():
                print(json.dumps(sandboxes.describe(name) if sandboxes.read(name) else {"name": name, "status": "unknown"}))
    except Refused as refusal:
        print(f"Refused: {refusal}", file=sys.stderr)
        return refusal.status
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        print(f"Failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
