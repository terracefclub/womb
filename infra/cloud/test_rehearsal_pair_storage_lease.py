"""Test the independently approved stock storage lease without a cloud endpoint."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict, replace
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_install as installer
import rehearsal_pair_storage_lease as storage
import rehearsal_production_pair as pair
from test_rehearsal_apply import create_foundation, create_host, digest, saved_plan, HOSTS
from test_rehearsal_lease import inventory, resource
from test_rehearsal_production_pair import RUN, START
from test_rehearsal_production_provider import FullAdapter


class Fixture:
    def __init__(self, root):
        self.root = root
        original = FullAdapter(root)
        self.directory = original.directory
        self.api = original.api
        self.creates = []
        self.armed = False
        self.ssh = shutil.which("ssh-keygen")
        assert self.ssh is not None
        self.operator = self.directory / "operator-ed25519"
        self.key = root / "independent-reviewer"
        for key in (self.operator, self.key):
            self.keygen("-t", "ed25519", "-N", "", "-f", str(key))
        self.source = root / "source"
        cleanup = self.source / "infra/cloud/rehearsal_lease.py"
        cleanup.parent.mkdir(parents=True)
        shutil.copyfile(Path(lease.__file__), cleanup)
        local = self.directory / "rehearsal_lease.py"
        shutil.copyfile(cleanup, local)
        local.chmod(0o600)
        source_pin = driver.tree_manifest(self.source)
        self.token = self.directory / "provider-token"
        self.token.write_bytes(b"synthetic-storage-token-12345\n")
        self.token.chmod(0o600)
        credentials = hashlib.sha256(self.token.read_bytes().strip()).hexdigest()
        self.api.credential_sha256 = credentials
        nonce = storage.rescue.write_proof_nonce(self.directory / "original-relay-bootstrap-nonce")
        self.plan = storage.StoragePlan(
            RUN, "f" * 32, "nbg1", "hel1", "cpx22", "8.8.8.8/32", "8.8.8.8/32",
            original.plan.baseline_sha256, original.plan.creator_sha256, source_pin,
            self.operator.with_suffix(".pub").read_text().strip(), nonce,
            START + 20060, START + 21600,
        )
        self.settings = root / "storage-authority"
        self.settings.mkdir(mode=0o700)
        tools = root / "tools"
        tools.mkdir()
        (tools / "pulumi").symlink_to(self.ssh)
        self.path = self.settings / "config.json"
        lease.write_private(self.path, {
            "schema": 1, "plan": asdict(self.plan), "approved_sha256": self.plan.approval_sha256(),
            "credential_sha256": credentials, "approval_public_key": self.key.with_suffix(".pub").read_text().strip(),
            "config": {"run_directory": str(self.directory), "source": str(self.source),
                       "python": sys.executable, "credential_file": str(self.token), "manifest_sha256": source_pin,
                       "sudo": self.ssh, "unit_path": str(tools), "child_path": str(Path(self.ssh).parent),
                       "ssh_keygen": self.ssh},
        })
        self.lease = storage.StorageLease(self.path, hashlib.sha256(self.path.read_bytes()).hexdigest(), self)
        self.binding = 0
        self.units = []
        self.fail_after = None

    def keygen(self, *args):
        subprocess.run([self.ssh, *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)

    def review(self, phase, sha, _deadline, *, namespace=storage.NAMESPACE):
        message = self.root / f"{phase}.message"
        message.write_bytes(storage.storage_approval_message(self.plan, phase, sha))
        self.keygen("-Y", "sign", "-f", str(self.key), "-n", namespace, str(message))
        signature = self.settings / f"{phase}-approval.sig"
        message.with_suffix(".message.sig").replace(signature)
        signature.chmod(0o600)

    def identity(self, run, phase, action, *, user):
        unit = f"terrace-cloud-{run}-{phase}-{action}.service"
        assert self.units[-1] == "--unit=" + unit and user == self.lease.cfg.user
        return unit

    def settle(self, _remaining):
        return True

    def run(self, argv, _budget, **_kwargs):
        if argv[0] == self.ssh and argv[1:2] == ["-y"]:
            return driver.Outcome(0, self.operator.with_suffix(".pub").read_bytes())
        if argv[0] == driver.SYSTEMCTL:
            return driver.Outcome(0, b"not-found\n")
        if "--" in argv:
            self.units.append(next(item for item in argv if str(item).startswith("--unit=")))
            script, source, pin, phase, action, deadline, *approval = argv[argv.index("--") + 2 + len(driver.PYTHON_FLAGS):]
            assert script.endswith("rehearsal_pair_storage_lease.py")
            child = storage.StorageLease(source, pin, self)
            child._writer(phase, action, float(deadline), next(iter(approval), None), lambda: False)
            return driver.Outcome(int(self.fail_after == (phase, action)), b"")
        if "binding" in argv:
            manifest = self.lease._current()
            row = apply.observe_server(self.api, self.directory, manifest, "original", "relay")
            self.binding += 1
            lease.write_private(self.directory / f"original-relay-binding-{self.binding}.json", row)
        elif "--pin-proof" in argv:
            storage.rescue.prove_host_key(self.directory, "original", "relay")
        else:
            raise AssertionError("unexpected synthetic child")
        return driver.Outcome(0, b"")

    def lease_tool(self, _guard, _call, script, action, *_args):
        if (script, action) == ("rehearsal_lease.py", "prepare"):
            fd = os.open(self.directory / "lock", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
            lease.write_private(self.directory / "lease.json", {
                "schema": 1, "run": RUN, "expires": self.plan.expires_at,
                "credentialSha256": self.api.credential_sha256, "baseline": lease.baseline_from(self.api.inventory()),
            })
        elif (script, action) == ("rehearsal_timer.py", "arm"):
            self.armed = True
            lease.write_private(self.directory / "timer-armed.json", {"synthetic": True})
        elif (script, action) == ("rehearsal_timer.py", "ready"):
            assert self.armed
        elif (script, action) == ("rehearsal_lease.py", "cleanup"):
            with (self.directory / "lock").open("r+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lease.cleanup_locked(self.api, self.lease._current(), self.directory, "final", delay=0)
        elif (script, action) == ("rehearsal_timer.py", "disarm"):
            self.armed = False
        else:
            raise AssertionError("unexpected synthetic lease tool")

    def pulumi(self, _project, env, args, *, seconds, output=False, failure_receipt=None, targets=(), needles=()):
        assert env["HCLOUD_TOKEN"].encode("ascii") == self.token.read_bytes().strip()
        if args[:2] == ["stack", "init"]:
            return None
        phase = args[args.index("--stack") + 1]
        config = apply.read_json(self.directory / f"{phase}-input.json")
        probe = phase == "original"
        scope = apply.phase_targets(phase, RUN, probe_only=probe)
        secret = {**apply.PULUMI_SECRET_SIGNATURE, "ciphertext": "synthetic-ciphertext"}
        server_urns = [urn for urn, (kind, _) in scope.items() if kind == "servers"]
        if args[0] == "preview":
            plan = saved_plan(phase, probe_only=probe)
            for urn in server_urns:
                plan["resourcePlans"][urn]["goal"] = {"inputDiff": {"adds": {"userData": secret}}}
            lease.write_private(Path(args[-1]), plan)
            return digest(phase, probe_only=probe)
        if args[0] == "up":
            assert targets == scope and (self.directory / f"{phase}-dispatched.json").exists()
            self.creates.append(phase)
            if phase == "foundation":
                create_foundation(self.api.data)
                self.api.data["ssh_keys"][-1]["public_key"] = config["sshPublicKey"]
                self.api.data["firewalls"][-1]["rules"][0]["source_ips"] = config["sshCidrs"]
                return None
            assert config["probeOnly"] is True
            server_id, _, _ = HOSTS["relay"]
            create_host(self.api.data, "relay")
            self.api.data["servers"][-1]["location"]["name"] = config["location"]
            self.api.data["firewalls"][-1]["applied_to"].append({"type": "server", "server": {"id": server_id}})
            checkpoint = self.directory / "original/backend/.pulumi/stacks" / apply.PROJECT / "original.json"
            checkpoint.parent.mkdir(parents=True)
            lease.write_private(checkpoint, {"checkpoint": {"latest": {"resources": [
                {"urn": urn, "inputs": {"userData": secret}} for urn in server_urns
            ]}}})
            return None
        if phase == "foundation":
            return {"servers": [], "primary_ips": [], "firewalls": [8], "ssh_keys": [9]}
        server_id, ip_id, _ = HOSTS["relay"]
        return {"servers": [server_id], "primary_ips": [ip_id], "firewalls": [], "ssh_keys": []}

    def timer_ready(self, directory, manifest, credential):
        assert self.armed and directory == self.directory and credential == self.token
        assert self.lease._current() == manifest

    @contextmanager
    def isolated(self):
        host_key = self.key.with_suffix(".pub").read_text().split()[1]
        with ExitStack() as stack:
            for target, value in (
                (storage.time, ("time", lambda: START)),
                (storage, ("ProviderTransport", lambda *args, **kwargs: self.api)),
                (storage.lease, ("Api", lambda _token: self.api)),
                (storage.guard, ("verify_writer_identity", self.identity)),
                (storage.timer, ("check_ready", self.timer_ready)),
                (storage.rescue, ("verified_host_key", lambda *_: host_key)),
                (storage.apply, ("pulumi", self.pulumi)),
            ):
                stack.enter_context(patch.object(target, *value))
            stack.enter_context(patch.object(storage.guard.PairGuard, "_absent", lambda *_: True))
            stack.enter_context(patch.object(storage.guard.PairGuard, "_tool", autospec=True, side_effect=self.lease_tool))
            yield


class StorageLeaseTests(unittest.TestCase):
    def fixture(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        return Fixture(Path(scratch.name).resolve())

    def test_storage_writer_entrypoint_registers_signals_before_preview(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        with (patch.object(storage.sys, "platform", "linux"), patch("signal.signal") as register,
              patch.object(storage, "StorageLease") as constructor):
            code = storage.main(["/test/config.json", "a" * 64, "foundation", "preview", "900"])
            self.assertEqual(code, 0)
            self.assertEqual([row.args[0] for row in register.call_args_list], list(pair.SIGNALS))
            constructor.return_value._writer.assert_called_once()
            self.assertEqual(constructor.return_value._writer.call_args.args[:4], ("foundation", "preview", 900, None))

    def test_signed_storage_acquisition_and_exact_cleanup(self):
        fixture = self.fixture()
        with fixture.isolated():
            endpoint = fixture.lease.start(time.monotonic() + 1600, lambda: False, fixture.review)
            self.assertEqual((endpoint.run, endpoint.location, endpoint.server_id, endpoint.ip_id), (RUN, "hel1", 6, 7))
            self.assertTrue(endpoint.known_hosts.is_file())
            final_with_storage = fixture.lease.storage_inventory(time.monotonic() + 80, lambda: False)
            self.assertEqual(len(final_with_storage["servers"]), len(inventory()["servers"]) + 1)
            self.assertEqual(fixture.lease._phase_input("foundation")["sshCidrs"], ["8.8.8.8/32"])
            self.assertEqual(fixture.creates, ["foundation", "original"])
            self.assertEqual(len(fixture.units), 4)
            with self.assertRaisesRegex(pair.Refused, "synthetic purge"):
                fixture.lease.cleanup(time.monotonic() + 600, lambda: False)
            fixture.api.data["servers"].append(resource(42, "unrelated-main-run-server"))
            with self.assertRaisesRegex(pair.Refused, "baseline drift"):
                fixture.lease.cleanup(time.monotonic() + 600, lambda: False, purge_verified=True)
            self.assertTrue(fixture.armed)
            fixture.api.data["servers"].pop()
            result = fixture.lease.cleanup(time.monotonic() + 600, lambda: False, purge_verified=True)
            self.assertEqual(result["verifiedAbsent"], {"servers": [6], "primary_ips": [7],
                                                       "firewalls": [8], "ssh_keys": [9]})
            self.assertFalse(fixture.armed)
            self.assertEqual(fixture.api.inventory(), inventory())

    def test_stock_proof_can_cross_initial_binding_age(self):
        fixture = self.fixture()
        run = fixture.run
        wall = START
        refreshed = threading.Event()
        stop_refresh = threading.Event()

        def slow_stock(argv, budget, **kwargs):
            nonlocal wall
            if "refresh-binding" in argv:
                self.assertFalse(kwargs["foreground"])
                config, sha, phase, action, deadline = argv[-5:]
                self.assertEqual((config, sha, phase, action),
                                 (str(fixture.path), fixture.lease.sha, "original", "refresh-binding"))
                self.assertLessEqual(budget, storage.BINDING_OBSERVATION_SECONDS)
                if refreshed.is_set():
                    self.assertTrue(stop_refresh.wait(2))
                    return driver.Outcome(0, b"")
                wall = START + 100
                child = storage.StorageLease(config, sha, fixture)
                child._refresh_binding(child._call("start", float(deadline), kwargs["interrupted"]))
                refreshed.set()
                return driver.Outcome(0, b"")
            if "--pin-proof" in argv:
                self.assertGreater(budget, storage.rescue.BINDING_MAX_AGE)
                self.assertLessEqual(budget, storage.STOCK_PROOF_SECONDS)
                self.assertTrue(refreshed.wait(2))
                wall = START + storage.rescue.BINDING_MAX_AGE + 10
                stop_refresh.set()
            return run(argv, budget, **kwargs)

        with (fixture.isolated(), patch.object(storage.time, "time", lambda: wall),
              patch.object(fixture, "run", slow_stock), patch.object(installer, "REFRESH_SECONDS", 0.05)):
            endpoint = fixture.lease.start(time.monotonic() + 1600, lambda: False, fixture.review)
            self.assertEqual(endpoint.server_id, 6)
            observations = sorted(storage.rescue.read_json(path)[0]["observedAt"]
                                  for path in fixture.directory.glob("original-relay-binding-*.json"))
            self.assertEqual(observations, [START, START + 100, wall])

    def test_stock_refresh_failure_cancels_proof_and_cleans_exact_lease(self):
        fixture = self.fixture()
        run = fixture.run
        observe = storage.apply.observe_server

        def drift(api, directory, manifest, phase, role):
            binding = observe(api, directory, manifest, phase, role)
            if list(directory.glob("original-relay-binding-*.json")):
                binding["ipv4"] = "8.8.4.4"
            return binding

        def failing_stock(argv, budget, **kwargs):
            if "refresh-binding" in argv:
                config, sha, _, _, deadline = argv[-5:]
                child = storage.StorageLease(config, sha, fixture)
                with self.assertRaisesRegex(pair.Refused, "binding changed"):
                    child._refresh_binding(child._call("start", float(deadline), kwargs["interrupted"]))
                return driver.Outcome(1, b"")
            if "--pin-proof" in argv:
                limit = time.monotonic() + 2
                while not kwargs["interrupted"]() and time.monotonic() < limit:
                    time.sleep(0.01)
                self.assertTrue(kwargs["interrupted"]())
                return driver.Outcome(1, b"", reason="interrupted")
            return run(argv, budget, **kwargs)

        with (fixture.isolated(), patch.object(storage.apply, "observe_server", drift),
              patch.object(fixture, "run", failing_stock), patch.object(installer, "REFRESH_SECONDS", 0.05)):
            with self.assertRaisesRegex(pair.Refused, "provider binding refresh failed"):
                fixture.lease.start(time.monotonic() + 1600, lambda: False, fixture.review)
            self.assertEqual(len(list(fixture.directory.glob("original-relay-binding-*.json"))), 1)
            self.assertFalse((fixture.directory / storage.EXPOSED).exists())
            self.assertEqual(fixture.api.inventory(), inventory())
            self.assertFalse(fixture.armed)

    def test_stale_binding_cannot_be_renewed_after_freshness_lapses(self):
        fixture = self.fixture()
        with fixture.isolated():
            fixture.lease.start(time.monotonic() + 1600, lambda: False, fixture.review)
            prefix = "original-relay-binding-*.json"
            before = set(fixture.directory.glob(prefix))
            stale = START + storage.rescue.BINDING_MAX_AGE + 1
            with (patch.object(storage.time, "time", return_value=stale),
                  self.assertRaisesRegex(storage.rescue.Rejected, "expired or stale")):
                fixture.lease._refresh_binding(fixture.lease._call("start", time.monotonic() + 60, lambda: False))
            self.assertEqual(set(fixture.directory.glob(prefix)), before)

    def test_foreign_signature_and_lost_ack_both_fail_closed(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                fixture = self.fixture()
                with fixture.isolated():
                    if lost:
                        fixture.fail_after = ("foundation", "apply")
                        review = fixture.review
                    else:
                        def review(*args):
                            return fixture.review(*args, namespace="terrace-production-pair-v1")
                    with self.assertRaises(lease.Rejected):
                        fixture.lease.start(time.monotonic() + 1600, lambda: False, review)
                    self.assertEqual(fixture.creates, ["foundation"] if lost else [])
                    self.assertEqual(fixture.api.inventory(), inventory())
                    self.assertFalse(fixture.armed)

    def test_refuses_same_site_wide_ssh_and_impossible_cleanup_reserve(self):
        fixture = self.fixture()
        for changes in ({"location": "fsn1"}, {"reader_cidr": "0.0.0.0/0"}, {"pair_run": RUN},
                        {"pair_expires_at": fixture.plan.expires_at - 900}):
            with self.subTest(changes=changes), self.assertRaises(lease.Rejected):
                replace(fixture.plan, **changes).check()
        with patch.object(storage.driver, "window_conflicts", return_value=True):
            with self.assertRaisesRegex(pair.Refused, "available window"):
                fixture.plan.check_window(START, starting=True)


if __name__ == "__main__":
    unittest.main()
