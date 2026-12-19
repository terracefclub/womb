"""Run the production-pair workflow against a recording systemd and lease command boundary."""

from dataclasses import replace
import hashlib
import os
from pathlib import Path
import pwd
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_pair_guard as guard
import rehearsal_production_transition as transition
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
        self.cfg.user = pwd.getpwuid(os.getuid()).pw_name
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
        result = f.execute()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(f.runner.live, {"unrelated.service"})
        self.assertEqual([e[1] for e in f.runner.events if e[0] == "stop"], f.guard.writers)
        self.assertEqual([e for e in f.runner.events if isinstance(e, str)],
                         ["prepare", "arm", "ready", "abort", "disarm"])
        self.assertEqual(f.runner.events[-12:], [("read", u) for u in f.guard.expiry + f.guard.writers])

    def test_expiry_readiness_reconstructs_external_authority_without_local_armed_flag(self):
        f = self.fixture()
        pair.lease.write_private(f.directory / "lease.json", f.manifest)
        pair.lease.write_private(f.directory / guard.STARTED, {
            "run": RUN, "approvedSha256": f.plan.approval_sha256(),
        })
        authority = transition.Authority(
            f.plan, f.plan.approval_sha256(), f.plan.adapter_sha256, f.guard.credential,
            lambda: f.plan.production_inputs_sha256, lambda: False, lambda: {},
        )
        f.guard.armed = False
        with patch.object(guard, "verify_writer_identity", return_value=f"terrace-cloud-{RUN}-original-preview.service") as writer, patch.object(guard.timer, "check_ready") as ready:
            self.assertTrue(f.guard.writer_expiry_ready(authority, "original", "preview"))
        writer.assert_called_once_with(RUN, "original", "preview", user=f.cfg.user)
        ready.assert_called_once_with(f.directory, f.manifest, f.cfg.credential_file)

    def test_parent_expiry_ready_remains_distinct_for_retirement_and_cleanup(self):
        f = self.fixture()
        pair.lease.write_private(f.directory / "lease.json", f.manifest)
        f.guard.armed = True
        with patch.object(f.guard, "_inputs") as inputs, patch.object(guard.timer, "check_ready") as ready, \
                patch.object(guard, "verify_writer_identity") as writer:
            self.assertTrue(f.guard.expiry_ready())
        inputs.assert_called_once_with()
        ready.assert_called_once_with(f.directory, f.manifest, f.cfg.credential_file)
        writer.assert_not_called()
        f.guard.armed = False
        with self.assertRaises(guard.Refused):
            f.guard.expiry_ready()

    def test_expiry_readiness_refuses_missing_or_changed_external_authority(self):
        for change in ("approval", "adapter", "credential", "inputs", "phase", "action"):
            with self.subTest(change=change):
                f = self.fixture()
                pair.lease.write_private(f.directory / "lease.json", f.manifest)
                pair.lease.write_private(f.directory / guard.STARTED, {
                    "run": RUN, "approvedSha256": f.plan.approval_sha256(),
                })
                kwargs = {}
                if change == "approval":
                    kwargs["approved_sha256"] = "0" * 64
                elif change == "adapter":
                    kwargs["adapter_sha256"] = "1" * 64
                elif change == "credential":
                    kwargs["credential_sha256"] = "2" * 64
                elif change == "inputs":
                    kwargs["current_production_inputs_sha256"] = lambda: "3" * 64
                authority = transition.Authority(
                    f.plan, kwargs.get("approved_sha256", f.plan.approval_sha256()),
                    kwargs.get("adapter_sha256", f.plan.adapter_sha256),
                    kwargs.get("credential_sha256", f.guard.credential),
                    kwargs.get("current_production_inputs_sha256", lambda: f.plan.production_inputs_sha256),
                    lambda: False, lambda: {},
                )
                phase, action = ("bogus", "preview") if change == "phase" else ("original", "host-boot" if change == "action" else "preview")
                with patch.object(guard.timer, "check_ready") as ready:
                    if change in {"phase", "action"}:
                        with self.assertRaises(guard.Refused):
                            f.guard.writer_expiry_ready(authority, phase, action)
                    else:
                        unit = f"terrace-cloud-{RUN}-original-preview.service"
                        with patch.object(guard, "verify_writer_identity", return_value=unit) as writer:
                            with self.assertRaises(guard.Refused):
                                f.guard.writer_expiry_ready(authority, phase, action)
                        writer.assert_called_once()
                ready.assert_not_called()

    def test_writer_identity_requires_exact_unit_pid_and_restricted_service(self):
        unit = f"terrace-cloud-{RUN}-original-preview.service"
        owner = pwd.getpwuid(os.getuid()).pw_name
        expected = {"Id": unit, "MainPID": "123", "ControlPID": "0", "User": owner,
                    "KillMode": "control-group", "Type": "exec",
                    "RuntimeMaxUSec": "3min 50s", "TimeoutStopUSec": "10s", "UMask": "0077",
                    "NoNewPrivileges": "yes", "LimitCORE": "0", "LimitCORESoft": "0"}
        reader = lambda requested, properties: expected if requested == unit and set(properties) == set(expected) else {}
        self.assertEqual(guard.verify_writer_identity(
            RUN, "original", "preview", user=owner, pid=123,
            cgroup=f"0::/system.slice/{unit}\n", read_properties=reader), unit)
        for phase, action, pid, cgroup, user, props in (
            ("replacement", "preview", 123, f"0::/system.slice/{unit}\n", owner, expected),
            ("original", "apply", 123, f"0::/system.slice/{unit}\n", owner, expected),
            ("original", "preview", 124, f"0::/system.slice/{unit}\n", owner, expected),
            ("original", "preview", 123, "0::/system.slice/other.service\n", owner, expected),
            ("original", "preview", 123, f"0::/system.slice/{unit}\n", "root", expected),
            ("original", "preview", 123, f"0::/system.slice/{unit}\n", owner, dict(expected, User="root")),
            ("original", "preview", 123, f"0::/system.slice/{unit}\n", owner, dict(expected, NoNewPrivileges="no")),
            ("original", "preview", 123, f"0::/system.slice/{unit}\n", owner, dict(expected, LimitCORE="infinity")),
            ("original", "preview", 123, f"0::/system.slice/{unit}\n", owner, dict(expected, LimitCORESoft="infinity")),
        ):
            with self.subTest(phase=phase, action=action, pid=pid, user=user):
                with self.assertRaises(guard.Refused):
                    guard.verify_writer_identity(RUN, phase, action, user=user, pid=pid, cgroup=cgroup,
                                                 read_properties=lambda _unit, _expected: props)

    def test_pair_writer_constructor_preserves_driver_bounds_and_disables_core_dumps(self):
        f = self.fixture()
        argv = ["/fixture/python", "writer.py", "apply"]
        command = guard.bounded_writer_unit(f.cfg, "original", "apply", argv)
        self.assertIn(f"--unit=terrace-cloud-{RUN}-original-apply.service", command)
        self.assertIn("--uid=" + f.cfg.user, command)
        self.assertIn("--property=RuntimeMaxSec=230", command)
        self.assertIn("--property=TimeoutStopSec=10s", command)
        self.assertIn("--property=KillMode=control-group", command)
        self.assertIn("--property=NoNewPrivileges=yes", command)
        self.assertIn("--property=LimitCORE=0", command)
        self.assertNotIn("--property=LimitCORESoft=0", command)
        self.assertEqual(command[-len(argv)-1], "--")
        for bad in ([], ["--uid=root"], ["python"]):
            with self.assertRaises(guard.Refused):
                guard.bounded_writer_unit(f.cfg, "original", "apply", bad)
        self.assertEqual(command[-len(argv):], argv)
        f.cfg.user = "operator" if f.cfg.user != "operator" else "nobody"
        with self.assertRaises(guard.Refused):
            guard.bounded_writer_unit(f.cfg, "original", "apply", argv)
        with patch.object(guard.os, "getuid", return_value=0), patch.object(
                guard.pwd, "getpwuid", return_value=type("Passwd", (), {"pw_name": "root"})()):
            f.cfg.user = "root"
            with self.assertRaises(guard.Refused):
                guard.bounded_writer_unit(f.cfg, "original", "apply", argv)

    def test_writer_identity_uses_non_operator_builder_owner_and_refuses_root(self):
        unit = f"terrace-cloud-{RUN}-original-preview.service"
        owner = "builder"
        properties = {"Id": unit, "MainPID": "123", "ControlPID": "0", "User": owner,
                      "KillMode": "control-group", "Type": "exec", "RuntimeMaxUSec": "3min 50s",
                      "TimeoutStopUSec": "10s", "UMask": "0077", "NoNewPrivileges": "yes",
                      "LimitCORE": "0", "LimitCORESoft": "0"}
        with patch.object(guard.pwd, "getpwuid", return_value=type("Passwd", (), {"pw_name": owner})()):
            self.assertEqual(guard.verify_writer_identity(
                RUN, "original", "preview", user=owner, pid=123,
                cgroup=f"0::/system.slice/{unit}\n",
                read_properties=lambda _unit, _expected: properties), unit)
            with self.assertRaises(guard.Refused):
                guard.verify_writer_identity(
                    RUN, "original", "preview", user="operator", pid=123,
                    cgroup=f"0::/system.slice/{unit}\n",
                    read_properties=lambda _unit, _expected: properties)
        with patch.object(guard.os, "getuid", return_value=0), patch.object(
                guard.pwd, "getpwuid", return_value=type("Passwd", (), {"pw_name": "root"})()):
            with self.assertRaises(guard.Refused):
                guard.verify_writer_identity(RUN, "original", "preview", user="root", pid=123,
                                             cgroup=f"0::/system.slice/{unit}\n",
                                             read_properties=lambda _unit, _expected: properties)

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
