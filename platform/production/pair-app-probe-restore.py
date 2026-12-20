"""Exercise the production app restore adapter inside VM07's clean replacement."""

from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace


def require(condition):
    if not condition:
        raise RuntimeError()


def main(source, nixos, workspace, fixture, primary_port, repository_port, covered, taken):
    sys.path[:0] = [source, nixos]
    import rehearsal_lease as lease
    from rehearsal_lease_driver import Runner
    import rehearsal_pair_app as app
    import rehearsal_pair_hosts as hosts
    from rehearsal_pair_reader import MAX_EXPECTED
    import rehearsal_production_pair as pair

    expected = lease.parse_json(lease.read_private(workspace / "snapshot.json", MAX_EXPECTED))
    state = lease.parse_json(lease.read_private(workspace / "seed.json", 4096))
    require(set(state) == set(pair.ROLE_DATA["app"]) and all(map(pair.is_digest, state.values())))
    require(hashlib.sha256((fixture / "jail/repository/app/config").read_bytes()).hexdigest()
            == expected["configSha256"])
    private_state = Path("/var/lib/terrace-production")
    for path in (private_state / "adopted", private_state / "adopting", private_state / "timers-held",
                 private_state / "service-timers-held", Path("/var/lib/terrace-restore"),
                 Path("/var/lib/postgresql/18/PG_VERSION"), Path("/var/lib/terrace-cms/migrated-revision"),
                 Path("/var/lib/terrace-secrets/secrets.sops.json")):
        require(not os.path.lexists(path))

    run = "adec" * 8
    directory = workspace / run
    directory.mkdir(mode=0o700)
    identity = directory / "operator-ed25519"
    keygen = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(identity)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=10)
    require(keygen.returncode == 0)
    operator_public = fixture / "operator.pub"
    with operator_public.open("xb") as stream:
        stream.write(identity.with_suffix(".pub").read_bytes())
    operator_public.chmod(0o644)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    system = str(Path("/run/current-system").resolve(strict=True))
    pin = directory / "replacement-app-installed-known-hosts"
    guest_key = Path("/etc/ssh/ssh_host_ed25519_key.pub").read_text().split()[:2]
    require(len(guest_key) == 2 and guest_key[0] == "ssh-ed25519")
    pin.write_text("127.0.0.1 " + " ".join(guest_key) + "\n")
    original = pair.Host("original", "app", 1, 1)
    replacement = pair.Host("replacement", "app", 2, 2)
    endpoint = hosts.Endpoint(replacement, "127.0.0.1", pin, identity, boot, system)
    plan = pair.Plan(run, *(pair.digest(name) for name in (
        "creator", "inputs", "baseline", "adapter", "builder", "storage", "reader")), int(time.time()) + 1800)
    require(0 < covered <= taken <= time.time())
    snapshot = pair.Snapshot(original, plan.storage_scope, expected["snapshotId"], expected["configSha256"],
                             expected["escrowSha256"], pair.digest(state), covered, taken)
    config = SimpleNamespace(run=run, ssh=None, python=sys.executable,
                             child_env=lambda: {"PATH": os.environ["PATH"], "HOME": "/root", "LANG": "C.UTF-8"})
    runner = Runner()

    def unexpected(*_args):
        raise RuntimeError()

    class GuestRestore(hosts.PairHosts):
        # Provider placement and Mac review are covered outside this fixture.
        # Preserve the real manifest receipt, secret delivery, SSH, holds and deadlines.
        def _scope(self, call, *steps):
            require(call.plan == plan and call.directory == directory and call.step in steps)

        def _restoration_inputs(self, call, host, candidate, _baseline):
            require(call.step == "restore-app" and host == replacement and candidate == snapshot)
            return endpoint, state

        def _installed(self, call, host, address):
            require(call.directory == directory and host == replacement and address == endpoint.address)
            return endpoint, lease.read_private(pin, 4096)

    class LocalRepositoryForward:
        def ssh_arguments(self, call, observed):
            require(call.step == "restore-app" and observed == endpoint)
            return ("-o", "ExitOnForwardFailure=yes", "-R",
                    f"127.0.0.1:{primary_port}:127.0.0.1:{repository_port}")

    ciphertext = directory / "production-pair-replacement-secrets/hosts/app/secrets.sops.json"
    ciphertext.parent.mkdir(parents=True, mode=0o700)
    ciphertext.write_bytes(lease.read_private(workspace / "replacement.sops.json", 1024 * 1024))
    ciphertext_sha256 = hashlib.sha256(ciphertext.read_bytes()).hexdigest()

    def deliver(call, installed):
        adapter.deliver_encrypted(call, installed, ciphertext, ciphertext_sha256)

    adapter = GuestRestore(config, runner, unexpected, deploy_secrets=deliver, observe_seed=unexpected,
                           observe_replacement=unexpected, repository_config=unexpected,
                           forward=LocalRepositoryForward())

    def context(step):
        bound = pair.BOUNDS[step]
        return pair.Call(plan, directory, step, bound, lambda: False, time.monotonic() + bound, time.monotonic)

    call = context("restore-app")
    manifest = directory / hosts.record_name("app", "manifest")
    lease.write_private(manifest, expected)
    adapter._journal(call, hosts.record_name("app", "backup"), {
        "snapshot": asdict(snapshot), "manifestSha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
    })
    phase = "restore"
    try:
        restored = adapter.restore(call, replacement, snapshot)
        require(restored == pair.Restored(replacement, snapshot, state, True))
        restore_seconds = round(pair.BOUNDS[call.step] - (call.deadline - time.monotonic()), 1)
        phase = "replacement-readback"
        verify = context("verify-replacement")
        adapter._active_holds(verify, endpoint)
        adapter._ssh(verify, endpoint, hosts.VERIFY_IDENTITY, seconds=15)
        observed = adapter._ssh(verify, endpoint, app.EXECUTE, (app.NATIVE.read_text(), "observe"), seconds=90,
                                reserve=12)
        require(lease.parse_json(observed) == state)
        adapter._active_holds(verify, endpoint)
    except Exception:
        print("Pair app replacement failed at " + phase + ".", flush=True)
        diagnostic = directory / f"production-pair-replacement-app-{call.step if phase == 'restore' else 'verify-replacement'}-failure.json"
        if diagnostic.is_file():
            failure = pair.private_json(directory, diagnostic.name)
            if failure.get("source") in ("guest", "probe") and type(failure.get("line")) is int:
                print(f"Pair app {failure['source']} source line {failure['line']}.", flush=True)
        return 1
    finally:
        operator_public.unlink()
        identity.unlink()
        identity.with_suffix(".pub").unlink()
        ciphertext.unlink()
    print(f"Pair app restored and verified in {restore_seconds:.1f}s.")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    try:
        source, nixos, workspace, fixture, primary_port, repository_port, covered, taken = sys.argv[1:]
        result = main(source, nixos, Path(workspace), Path(fixture), int(primary_port), int(repository_port),
                      int(covered), int(taken))
    except Exception:
        print("Pair app replacement fixture setup failed.", flush=True)
        result = 1
    raise SystemExit(result)
