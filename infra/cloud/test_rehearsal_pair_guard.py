"""Run the production-pair workflow against a recording systemd and lease command boundary."""

from dataclasses import replace
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_pair_guard as guard
from rehearsal_lease_driver import Config, Outcome, SYSTEMCTL, tree_manifest
from test_rehearsal_production_pair import LocalPair, RUN, pair


class Commands:
    def __init__(self, fixture):
        self.fixture = fixture
        self.events = []
        self.live = set()
        self.stuck = False
        self.stop_code = 0
        self.unsettled = False
        self.bad_property = None
        self.failure = None

    def abort_current(self):
        self.events.append("abort")

    def settle(self, seconds):
        assert 0 < seconds <= 30
        return not self.unsettled

    def run(self, argv, timeout, *, cwd, env, **kwargs):
        f = self.fixture
        assert timeout > 0 and cwd == f.directory and env == f.cfg.child_env()
        assert kwargs["grace"] == 5
        if argv[0] == SYSTEMCTL:
            _, action, unit, prop, mode = argv
            assert action == "show" and unit in f.guard.writers + f.guard.expiry
            self.events.append(("read", unit))
            if mode == "--value":
                assert prop == "--property=LoadState"
                return Outcome(0, b"loaded\n" if unit in self.live else b"not-found\n")
            assert mode == "--all"
            data = {"Id": unit, "ActiveState": "inactive", "LoadState": "not-found", "SubState": "dead", "Job": ""}
            if unit.endswith(".service"):
                data.update(MainPID="0", ControlPID="0", ControlGroup="")
            assert set(prop.removeprefix("--property=").split(",")) == set(data)
            if unit in self.live:
                data.update(ActiveState="active", LoadState="loaded")
            if self.bad_property in data:
                data[self.bad_property] = "unexpected"
            return Outcome(0, "".join(f"{k}={v}\n" for k, v in data.items()).encode())
        if argv[0] == f.cfg.sudo:
            assert argv[1:4] == ["-n", SYSTEMCTL, "stop"] and len(argv) == 5
            assert argv[4] in f.guard.writers
            self.events.append(("stop", argv[4]))
            if not self.stuck:
                self.live.remove(argv[4])
            return Outcome(self.stop_code, b"")
        action = argv[5]
        self.events.append(action)
        name = "rehearsal_lease.py" if action == "prepare" else "rehearsal_timer.py"
        expected = f.cfg.py("infra", "cloud", name) + [action, "--directory", str(cwd),
                                                        "--credential-file", str(f.cfg.credential_file)]
        if action == "prepare":
            expected += ["--run", RUN, "--expires", str(f.plan.expires_at)]
            pair.lease.write_private(cwd / "lease.json", f.manifest)
        elif action == "arm":
            f.armed = True
            self.live.add(f.guard.expiry[0])
        elif action == "ready":
            assert f.armed
        elif action == "disarm":
            assert (cwd / "closed.json").exists()
            if self.failure != "timer-leak":
                self.live.discard(f.guard.expiry[0])
                f.armed = False
        else:
            raise AssertionError("unexpected command")
        assert argv == expected
        return Outcome(int(self.failure == action), b"")


class Guarded(LocalPair):
    def __init__(self, root):
        super().__init__(root)
        src = root / "src"
        cloud = src / "infra/cloud"
        cloud.mkdir(parents=True)
        script = "rehearsal_lease.py"
        for parent in (cloud, self.directory):
            pair.lease.write_private(parent / script, {"cleanup": "synthetic"})
        self.cfg = Config(self.directory, source=src, manifest_sha256=tree_manifest(src))
        pair.lease.write_private(self.cfg.credential_file, {"fixture": True})
        key = hashlib.sha256(self.cfg.credential_file.read_bytes().strip()).hexdigest()
        self.manifest["credentialSha256"] = key
        self.runner = Commands(self)
        self.guard = guard.PairGuard(self.cfg, self.runner, self.plan, key)
        for method in ("arm_expiry", "stop_local_writers", "verify_local", "disarm_expiry", "verify_expiry_inactive"):
            setattr(self, "_op_" + method, getattr(self.guard, method))


class GuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cgroups = self.root / "units"
        self.cgroups.mkdir()
        self.enterContext(patch.object(guard.timer, "CGROUP", self.cgroups))
        self.enterContext(patch.object(guard.time, "sleep"))

    def fixture(self):
        return Guarded(Path(tempfile.mkdtemp(dir=self.root)))

    def test_success_stops_only_ten_run_writers_and_rechecks_all_units(self):
        f = self.fixture()
        self.assertEqual(set(f.guard.writers), {
            f"terrace-cloud-{RUN}-{suffix}.service" for suffix in (
                "foundation-preview", "foundation-apply", "original-preview", "original-apply",
                "replacement-preview", "replacement-apply", "original-app-apply", "original-relay-apply",
                "replacement-app-apply", "replacement-relay-apply")})
        f.runner.live.add("unrelated.service")
        f.before["stop-local-writers"] = lambda _: f.runner.live.update(f.guard.writers)
        with patch.object(guard.timer, "check_ready") as ready:
            f.before["retire-original"] = lambda _: self.assertTrue(f.guard.expiry_ready())
            result = f.execute()
            ready.assert_called_once_with(f.directory, f.manifest, f.cfg.credential_file)
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(f.runner.live, {"unrelated.service"})
        self.assertEqual([e[1] for e in f.runner.events if e[0] == "stop"], f.guard.writers)
        self.assertEqual([e for e in f.runner.events if isinstance(e, str)],
                         ["prepare", "arm", "ready", "abort", "disarm"])
        self.assertEqual(f.runner.events[-12:], [("read", u) for u in f.guard.expiry + f.guard.writers])

    def test_unclaimed_unit_is_never_stopped_or_disarmed(self):
        for which in ("writer", "timer"):
            f = self.fixture()
            unit = f.guard.writers[-1] if which == "writer" else f.guard.expiry[0]
            f.runner.live.add(unit)
            result = f.execute()
            self.assertEqual(result["failedStep"], "arm-expiry")
            self.assertNotIn("prepare", f.runner.events)
            self.assertNotIn("disarm", f.runner.events)
            self.assertEqual(f.runner.live, {unit})

    def test_evidence_drift_prevents_first_create(self):
        for fault in ("credential", "source", "copy", "baseline", "expires", "run", "scope", "ready"):
            with self.subTest(fault=fault):
                f = self.fixture()
                def change(call):
                    if fault == "scope":
                        f.guard.plan = replace(call.plan, expires_at=call.plan.expires_at - 1)
                    elif fault == "ready":
                        f.runner.failure = fault
                    elif fault in {"credential", "source", "copy"}:
                        path = {"credential": f.cfg.credential_file, "source": f.cfg.source / "new",
                                "copy": f.directory / "rehearsal_lease.py"}[fault]
                        path.write_bytes(b"changed")
                    else:
                        f.manifest[fault] = {}
                f.before["arm-expiry"] = change
                result = f.execute()
                self.assertEqual(result["failedStep"], "arm-expiry", result)
                self.assertNotIn("create-original", f.calls)
                self.assertEqual("arm" in f.runner.events, fault == "ready")

    def test_uncertain_cleanup_retains_expiry(self):
        for fault in ("stuck", "child", "cgroup", "MainPID", "ControlPID", "ControlGroup",
                      "Job", "SubState", "ActiveState", "Id", "LoadState"):
            with self.subTest(fault=fault):
                f = self.fixture()
                def leak(_):
                    if fault == "stuck":
                        f.runner.stuck = True
                        f.runner.live.add(f.guard.writers[-1])
                    elif fault == "child":
                        f.runner.unsettled = True
                    elif fault == "cgroup":
                        (self.cgroups / f.guard.writers[-1]).mkdir()
                    else:
                        f.runner.bad_property = fault
                f.before["stop-local-writers"] = leak
                result = f.execute()
                self.assertEqual(result["status"], "teardown-unverified", result)
                self.assertNotIn("cleanup", f.calls)
                self.assertNotIn("disarm", f.runner.events)
                self.assertTrue(f.armed)
                if fault == "cgroup":
                    (self.cgroups / f.guard.writers[-1]).rmdir()

    def test_stop_race_requires_verified_absence_and_never_swallows_other_errors(self):
        for code, stuck, expected in ((5, False, "passed"), (5, True, "teardown-unverified"),
                                      (1, False, "teardown-unverified")):
            with self.subTest(code=code, stuck=stuck):
                f = self.fixture()
                f.runner.stop_code = code
                f.runner.stuck = stuck
                f.before["stop-local-writers"] = lambda _: f.runner.live.add(f.guard.writers[-1])
                result = f.execute()
                self.assertEqual(result["status"], expected, result)
                self.assertEqual("disarm" in f.runner.events, expected == "passed")

    def test_no_dispatch_when_only_reaper_time_remains(self):
        f = self.fixture()
        def near_limit(call):
            f.monotonic = call.deadline - 24
        f.before["arm-expiry"] = near_limit
        result = f.execute()
        self.assertEqual(result["failedStep"], "arm-expiry")
        self.assertNotIn("prepare", f.runner.events)

    def test_surviving_timer_after_successful_disarm_is_a_failure(self):
        f = self.fixture()
        f.runner.failure = "timer-leak"
        result = f.execute()
        self.assertEqual(result["teardownFailures"], ["verify-expiry-inactive"], result)
        self.assertEqual(result["status"], "teardown-unverified")


if __name__ == "__main__":
    unittest.main()
