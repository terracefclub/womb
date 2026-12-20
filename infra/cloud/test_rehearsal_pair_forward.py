"""Check destination scoping and short-lived forwarding on real host command paths."""

from dataclasses import replace
from pathlib import Path
import shlex
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

import rehearsal_pair_forward as forward
import rehearsal_pair_hosts as hosts
from rehearsal_lease_driver import Outcome
from test_rehearsal_pair_hold import pair
from test_rehearsal_pair_hosts import HostFixture


# Global-shaped test strings only. The fixture never sends an SSH or TCP packet.
STORAGE = "8.8.8.45"
SOURCE = "9.9.9.9/32"


class ForwardFixture(HostFixture):
    def __init__(self, root):
        super().__init__(root)
        self.adapter.forward = forward.PairForward(STORAGE, self.plan.storage_scope, builder_source_cidr=SOURCE)
        self.with_forward = []
        self.closed = True

    def run(self, argv, timeout, **kwargs):
        assert self.closed
        assert "-N" not in argv and "-f" not in argv and "ControlMaster=no" in argv
        if "-R" not in argv:
            assert "ExitOnForwardFailure=yes" not in argv
            return super().run(argv, timeout, **kwargs)
        self.closed = False
        try:
            assert "ClearAllForwardings=yes" not in argv and "ExitOnForwardFailure=yes" in argv
            index = argv.index("-R")
            assert argv[index + 1] == f"127.0.0.1:22433:{STORAGE}:22"
            command = shlex.split(argv[-1])
            script = command[7]
            assert script.startswith(hosts.INSTALLED + forward.VERIFY_LISTENER)
            body = script.removeprefix(hosts.INSTALLED + forward.VERIFY_LISTENER)
            assert body in (hosts.NEW, hosts.LIST_SNAPSHOTS, hosts.BACKUP_PRIMARY, hosts.RESTORE_STAGE)
            self.with_forward.append((command[11], body))
            if self.fault == "failed-forward":
                return Outcome(255, b"protected SSH error", None, True)
            command[7] = hosts.INSTALLED + body
            sanitized = argv[:index - 2] + ["-o", "ClearAllForwardings=yes"] + argv[index + 2:-1]
            return super().run([*sanitized, shlex.join(command)], timeout, **kwargs)
        finally:
            self.closed = True


class PairForwardTest(unittest.TestCase):
    def fixture(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return ForwardFixture(Path(tmp.name).resolve())

    def test_one_forward_per_repository_command_for_both_cohorts(self):
        f = self.fixture()
        snapshots = f.original()
        replacement = f.replacement(snapshots)
        for host, snapshot in zip(replacement, snapshots, strict=True):
            f.adapter.restore(f.call(f"restore-{host.role}"), host, snapshot)
        expected = [(role, body) for role in pair.lease.ROLES
                    for body in (hosts.NEW, hosts.LIST_SNAPSHOTS, hosts.BACKUP_PRIMARY, hosts.LIST_SNAPSHOTS,
                                 hosts.LIST_SNAPSHOTS, hosts.RESTORE_STAGE)]
        self.assertCountEqual(f.with_forward, expected)
        self.assertTrue(f.closed)

    def test_failed_forward_has_no_native_result_or_second_role_dispatch(self):
        f = self.fixture()
        f.fault = "failed-forward"
        with self.assertRaises(pair.Refused):
            f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        self.assertTrue(f.closed)
        self.assertEqual(f.with_forward, [("app", hosts.NEW)])
        self.assertTrue(all(state == "blank" for state in f.state.values()))

    def test_rejects_unapproved_scope_step_phase_and_same_destination(self):
        f = self.fixture()
        endpoint = SimpleNamespace(host=f.hosts[0], address="8.8.4.11")
        scoped = f.adapter.forward
        self.assertEqual(scoped.ssh_arguments(f.call("hold-original"), endpoint)[-1],
                         f"127.0.0.1:22433:{STORAGE}:22")
        for case in (
            f.call("verify-replacement"), f.call("restore-app"),
            replace(f.call("hold-original"), plan=replace(f.plan, storage_scope="a" * 64)),
            f.call("hold-original", seconds=0),
        ):
            with self.subTest(step=case.step), self.assertRaises(pair.Refused):
                scoped.ssh_arguments(case, endpoint)
        with self.assertRaises(pair.Refused):
            scoped.ssh_arguments(f.call("hold-original"), SimpleNamespace(host=f.hosts[0], address=STORAGE))
        with self.assertRaises(InterruptedError):
            scoped.ssh_arguments(f.call("hold-original", cancelled=True), endpoint)

    def test_forward_disallows_unreviewed_ports_hosts_and_source_networks(self):
        for addr, cidr in (("127.0.0.1", SOURCE), ("8.8.8.45:23", SOURCE), ("8.8.8.45", "9.9.9.0/24"),
                           ("8.8.8.45", "10.0.0.1/32"), ("8.8.8.45", "8.8.8.45/32"),
                           ("offsite.invalid", SOURCE)):
            with self.subTest(addr=addr, cidr=cidr), self.assertRaises((ValueError, pair.Refused)):
                forward.PairForward(addr, "a" * 64, builder_source_cidr=cidr)

    def test_listener_check_rejects_wildcard_additional_and_unbound_sockets(self):
        for endpoints in (["127.0.0.1:22433"], ["0.0.0.0:22433"], [], ["127.0.0.1:22433", "[::]:22433"]):
            lines = "\n".join("LISTEN 0 128 " + address + " 0.0.0.0:*" for address in endpoints)
            fake_ss = f"ss() {{ printf '%s\\n' {shlex.quote(lines)}; }}\n"
            tested = subprocess.run(["bash", "-euo", "pipefail", "-c", fake_ss + forward.VERIFY_LISTENER],
                                    capture_output=True, check=False)
            self.assertEqual(tested.returncode == 0, endpoints == ["127.0.0.1:22433"])


if __name__ == "__main__":
    unittest.main()
