"""Opt-in, inert systemd smoke of the six bounded pair writer identities."""

import os
from pathlib import Path
import resource
import secrets
import subprocess
import sys
import tempfile
import time
import unittest

import rehearsal_pair_guard as guard
import rehearsal_provider_transport as transport


def check_child(directory, phase, action):
    # A fresh private directory with no provider credential, source project or lease.
    root = Path(directory)
    if set(root.iterdir()) or resource.getrlimit(resource.RLIMIT_CORE) != (0, 0):
        raise ValueError
    client = transport.ProviderTransport(
        root, root / "missing", "0" * 64, pulumi_binary=sys.executable,
        tool_path=str(guard.driver.SYSTEMD), deadline=time.monotonic() + 480, cancelled=lambda: False)
    client.bind_writer(phase, "create" if action == "apply" else "preview")
    if action == "apply":
        client.check_create_budget(phase)
    if not 0 < client.deadline - time.monotonic() <= transport.WRITER_SECONDS - transport.JOURNAL_SECONDS:
        raise ValueError
    print("verified", flush=True)


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("TERRACE_TEST_WRITER_UNITS") == "1",
                     "requires explicit opt-in on the Linux builder")
class WriterUnitTests(unittest.TestCase):
    def collect(self, cfg, name):
        if guard.timer.read_property(name, "LoadState") != "not-found":
            subprocess.run([cfg.sudo, "-n", guard.driver.SYSTEMCTL, "stop", name], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=25)
        for _ in range(40):
            if guard.timer.read_property(name, "LoadState") == "not-found":
                return
            time.sleep(0.1)
        self.fail("transient writer collection unverified")

    def test_inert_writer_identity_and_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / secrets.token_hex(16)
            root.mkdir(mode=0o700)
            cfg = guard.driver.Config(run_directory=root, unit_path=str(guard.driver.SYSTEMD))
            for phase in ("foundation", "original", "replacement"):
                for action in ("preview", "apply"):
                    name = guard._writer_unit(cfg.run, phase, action)
                    self.assertEqual(guard.timer.read_property(name, "LoadState"), "not-found")
                    command = guard.bounded_writer_unit(cfg, phase, action, [
                        sys.executable, "-B", str(Path(__file__).resolve()), "child", str(root), phase, action,
                    ])
                    try:
                        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=35)
                        self.assertEqual((result.returncode, result.stdout), (0, b"verified\n"))
                    finally:
                        self.collect(cfg, name)
            self.assertEqual(list(root.iterdir()), [])

    def test_interrupted_writer_is_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / secrets.token_hex(16)
            root.mkdir(mode=0o700)
            cfg = guard.driver.Config(run_directory=root, unit_path=str(guard.driver.SYSTEMD))
            name = guard._writer_unit(cfg.run, "foundation", "preview")
            self.assertEqual(guard.timer.read_property(name, "LoadState"), "not-found")
            command = guard.bounded_writer_unit(cfg, "foundation", "preview", [
                sys.executable, "-B", "-c", "import time; time.sleep(30)",
            ])
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            try:
                for _ in range(50):
                    if guard.timer.read_property(name, "ActiveState") == "active":
                        break
                    time.sleep(0.1)
                else:
                    self.fail("inert writer was never active")
            finally:
                try:
                    self.collect(cfg, name)
                finally:
                    process.wait(timeout=15)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "child":
        check_child(*sys.argv[2:])
    else:
        unittest.main()
