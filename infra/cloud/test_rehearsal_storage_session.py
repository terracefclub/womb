"""The storage-only rehearsal session on the signed synthetic lease. No provider or SSH."""

import base64
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_channel as channel
from rehearsal_pair_observer import controller_path
import rehearsal_pair_storage_lease as storage
import rehearsal_production_pair as pair
import rehearsal_storage_launch as launch
import rehearsal_storage_session as session
from test_rehearsal_lease import inventory
from test_rehearsal_pair_session import Host
from test_rehearsal_pair_storage_lease import Fixture
from test_rehearsal_production_pair import START


class SessionTests(unittest.TestCase):
    def exercise(self, fault=None, rehearse=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = Fixture(Path(directory.name).resolve())
        self.ran = []

        def passed(target, deadline, interrupted, facts):
            self.ran.append(target)
            # The storage host still exists while the rehearsal runs.
            self.assertEqual(len(fixture.api.inventory()["servers"]), len(inventory()["servers"]) + 1)
            facts.update(steps=47, snapshotsReadBack=2)

        def target(endpoint):
            self.host = Host(fixture, endpoint, fault)
            return self.host

        controller = session.StorageSession(fixture.lease, review=fixture.review, rehearse=rehearse or passed,
                                            target=target, now=lambda: START)
        self.controller = controller
        with fixture.isolated():
            result = controller.run()
        return fixture, result

    def assert_closed(self, fixture, result):
        self.assertTrue(result["storageDeleted"] and result["initialBaselineVerified"])
        self.assertEqual(result["teardownFailures"], [])
        self.assertFalse(fixture.armed)
        self.assertEqual(fixture.api.inventory(), inventory())

    def test_pass_purges_and_closes_the_lease(self):
        fixture, result = self.exercise()
        self.assertEqual((result["status"], result["pair"]["steps"], result["filePurgeVerified"]), ("passed", 47, True))
        self.assertEqual(self.ran, [self.host])
        self.assert_closed(fixture, result)
        plan = SimpleNamespace(run=result["storageRun"], pair_run=result["run"])
        self.assertEqual(launch.accept(result, plan, 2), 47)
        for change in ({"filePurgeVerified": False}, {"status": "failed"}, {"teardownFailures": ["x"]}, {"run": "0" * 32}):
            with self.assertRaises(pair.Refused):
                launch.accept({**result, **change}, plan, 2)
        with self.assertRaises(pair.Refused):
            launch.accept(result, plan, 1)

    def test_failed_or_interrupted_rehearsal_still_purges_and_closes(self):
        def failed(*_):
            raise pair.Refused("synthetic")

        def interrupted(*_):
            self.controller._signal(None, None)
            raise InterruptedError

        for rehearse, status in ((failed, "failed"), (interrupted, "interrupted")):
            with self.subTest(status=status):
                fixture, result = self.exercise(rehearse=rehearse)
                self.assertEqual(result["status"], status)
                self.assertTrue(self.host.purge_attempted and result["filePurgeVerified"])
                self.assert_closed(fixture, result)

    def test_lost_purge_answer_destroys_the_host_but_does_not_pass(self):
        fixture, result = self.exercise("purge-ack")
        self.assertEqual((result["status"], result["storagePurgeFailed"]), ("failed", True))
        self.assert_closed(fixture, result)


class EnvironmentTests(unittest.TestCase):
    def test_setuid_sudo_comes_before_the_system_copy(self):
        path = controller_path({"toolRoot": "/nix/store/tools"})
        with patch.dict(session.os.environ, {"USER": "builder"}):
            entries = session.rehearsal_environment(path, "/srv/lock")["PATH"].split(":")
        self.assertEqual(entries[0], str(Path(session.SUDO).parent))
        self.assertLess(entries.index("/run/wrappers/bin"), entries.index("/run/current-system/sw/bin"))
        self.assertIn("/nix/store/tools/bin", entries)


class LaunchTests(unittest.TestCase):
    ARGUMENTS = ["--builder", "tristan@builder", "--identity", "/k", "--known-hosts", "/h", "--root", "/srv/work", "--tfc-source",
                 "/srv/tfc", "--lock", "/srv/lock", "--revision", "a" * 40]

    def test_without_approval_nothing_reads_a_credential_or_provider(self):
        with (tempfile.TemporaryDirectory() as parent, patch.object(launch, "stage", return_value=("/srv/work/x", {}, "b" * 64)),
              patch.object(launch, "launch") as leased, patch.object(launch.lease, "read_private") as credential,
              redirect_stdout(io.StringIO()) as output):
            launch.main([*self.ARGUMENTS, "--workspace", parent + "/new"])
            leased.assert_not_called()
            credential.assert_not_called()
            self.assertIn("No lease was requested", output.getvalue())

    def test_lease_needs_an_open_window_a_public_address_and_a_credential(self):
        approved = [*self.ARGUMENTS, "--workspace", "/nonexistent/new", "--owner-approved-lease"]
        for extra in ([], ["--builder-cidr", "10.0.0.1/32", "--credential-file", "/t"], ["--builder-cidr", "8.8.8.0/24", "--credential-file", "/t"]):
            with self.assertRaises(pair.Refused):
                launch.arguments(approved + extra)
        # 20:00 UTC reaches into the maintenance block.
        with patch.object(launch.time, "time", return_value=START - START % 86400 + 20 * 3600), self.assertRaises(pair.Refused):
            launch.main([*approved, "--builder-cidr", "8.8.8.8/32", "--credential-file", "/t"])

    def test_builder_token_is_dropped_only_with_a_closed_lease(self):
        key = "ssh-ed25519 " + base64.b64encode(bytes.fromhex("0000000b7373682d6564323535313900000020") + b"\1" * 32).decode()
        prepared = {"run": "c" * 32, "creatorSha256": "1" * 64, "sourceSha256": "2" * 64, "storageKey": key, "nonceSha256": "3" * 64,
                    "source": "/srv/work/c/source", "credentialFile": "/srv/work/c/provider-token", "sudo": "/run/wrappers/bin/sudo",
                    "toolRoot": "/nix/store/tools", "tools": {"python": "/nix/store/python", "ssh_keygen": "/nix/store/ssh-keygen"}}
        shut = {"storageDeleted": True, "initialBaselineVerified": True, "teardownFailures": [], "filePurgeVerified": True,
                "status": "failed", "pair": {}}
        cases = ((shut, inventory(), True), ({**shut, "storageDeleted": False}, inventory(), False),
                 ({**shut, "teardownFailures": ["x"]}, inventory(), False), (None, inventory(), False),
                 (shut, {**inventory(), "servers": []}, False))
        for change, after, dropped in cases:
            with self.subTest(change=change), tempfile.TemporaryDirectory() as parent:
                workspace = Path(parent).resolve()
                token = workspace / "token"
                token.write_text("synthetic-token\n")
                token.chmod(0o600)
                args = SimpleNamespace(credential_file=token, builder_cidr="8.8.8.8/32", builder="b", identity="/k", known_hosts="/h")
                commands, documents = [], []

                def converse(argv, request, observer, *_, **__):
                    self.assertNotIn("synthetic-token", " ".join(argv) + repr(request))
                    documents.append(request["storage"])
                    if change is None:
                        raise pair.Refused("lost connection")
                    return {**change, "storageRun": "c" * 32, "run": "d" * 32}

                with (patch.object(launch, "ssh", side_effect=lambda _, command, **kw: commands.append(command)),
                      patch.object(launch, "ReadOnly", return_value=SimpleNamespace(inventory=lambda: after if documents else inventory())),
                      patch.object(launch, "converse", side_effect=converse), patch.object(launch.time, "time", return_value=START),
                      redirect_stderr(io.StringIO()) as errors, self.assertRaises(pair.Refused)):
                    launch.launch(args, workspace, "/srv/work/c", prepared, "4" * 64)
                self.assertEqual(any(command.startswith("rm ") for command in commands), dropped)
                self.assertEqual("still holds the provider token" in errors.getvalue(), not dropped)
                self.assertEqual(len(documents), 1)

    def test_plan_fits_the_storage_contract_and_reviews_come_first(self):
        key = "ssh-ed25519 " + base64.b64encode(bytes.fromhex("0000000b7373682d6564323535313900000020") + b"\1" * 32).decode()
        prepared = {"run": "c" * 32, "creatorSha256": "1" * 64, "sourceSha256": "2" * 64, "storageKey": key, "nonceSha256": "3" * 64}
        plan = launch.storage_plan(prepared, lease.baseline_from(inventory()), "8.8.8.8/32", START)
        self.assertEqual((plan.run, plan.location, plan.server_type), ("c" * 32, "hel1", "cpx22"))
        self.assertLess(START + storage.START_BUDGET + session.REHEARSAL_SECONDS, plan.pair_expires_at)
        self.assertEqual(launch.EVENTS, ("storage-foundation", "storage-original"))
        self.assertEqual(channel.EVENTS[:2], launch.EVENTS)


if __name__ == "__main__":
    unittest.main()
