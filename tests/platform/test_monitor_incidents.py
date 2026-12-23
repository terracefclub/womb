from contextlib import redirect_stderr, redirect_stdout
import fcntl
import http.client
import io
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import monitor_incidents
import monitor_observer
import monitor_heartbeat
import monitor_receive
import monitor_sink
import monitor_units

BASE = 1_800_000_000
MONITOR = "fixture-app"
PRIVATE = "private-fixture-marker"


class IncidentTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.scratch = Path(directory.name)
        self.evaluate_state = self.scratch / "check.state"
        self.watch_state = self.scratch / "observer.state"
        self.probe = self.scratch / "probe.json"
        self.approval = self.scratch / "approval.json"
        self.sink = self.scratch / "synthetic-sink.jsonl"
        self.probe_results()

    def probe_results(self, https="ok", tls="ok"):
        status = {"ok": 200, "unexpected_status": 503}.get(https)
        self.probe.write_text(json.dumps([{
            "id": "home", "surface": "origin", "expected_status": 200, "status": status,
            "https": https, "tls": tls,
        }]), encoding="utf-8")

    def approve(self, start=BASE - 10, end=BASE + 30):
        self.approval.write_text(json.dumps({"approved_at": start, "expires_at": end}), encoding="utf-8")

    def call(self, now, *arguments, expected_code=0):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(monitor_incidents.time, "time", return_value=now),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            status = monitor_incidents.main([str(arg) for arg in arguments])
        self.assertEqual(status, expected_code, err.getvalue())
        self.assertNotIn(PRIVATE, out.getvalue() + err.getvalue())
        if status:
            self.assertEqual(out.getvalue(), "")
            return None
        report = json.loads(out.getvalue())
        with self.sink.open("a", encoding="utf-8") as sink:
            for event in report["events"]:
                sink.write(json.dumps(event) + "\n")
        return report["events"]

    def evaluate(self, now, status=0, expected_code=0):
        return self.call(
            now, "evaluate", "--state", self.evaluate_state, "--monitor", MONITOR,
            "--probe", self.probe, "--health-exit", status, "--approval", self.approval,
            expected_code=expected_code,
        )

    def watch(self, now):
        return self.call(
            now, "watch", "--state", self.watch_state, "--monitor", MONITOR,
            "--heartbeat", self.evaluate_state, "--max-age", 60,
        )

    def test_edge_state_rejects_host_and_private_inputs_and_preserves_original(self):
        edge = ("evaluate", "--state", self.evaluate_state, "--monitor", "edge-demo",
                "--probe", self.probe)
        self.call(BASE, *edge, "--probe-only")
        original = self.evaluate_state.read_bytes()
        parsed = json.loads(original)
        self.assertEqual(parsed["mode"], "probe")
        self.assertEqual(set(parsed["subjects"]), {"https/origin/home", "probe-input"})
        for flags in (("--health-exit", 0), ("--probe-only", "--capacity"),
                      ("--probe-only", "--approval", self.approval)):
            self.call(BASE + 1, *edge, *flags, expected_code=2)
        self.probe.write_text(self.probe.read_text().replace("origin", "private"))
        self.call(BASE + 1, *edge, "--probe-only", expected_code=2)
        self.assertEqual(self.evaluate_state.read_bytes(), original)
        for data in ({"subjects": ["https/private/home", "probe-input"]}, {"hold": []},
                     {"subjects": ["host-health", "probe-input"]}, {"capacity": {}}):
            with self.assertRaises(ValueError):
                monitor_incidents.validate_state({**parsed, **data}, "probe", "edge-demo")

    def test_existing_host_state_cannot_be_replaced_by_edge_or_drained_as_edge(self):
        flags = ("--state", self.evaluate_state, "--monitor", "edge-existing")
        self.call(BASE, "evaluate", *flags, "--probe", self.probe, "--health-exit", 1)
        original = self.evaluate_state.read_bytes()
        self.call(BASE, "evaluate", *flags, "--probe", self.probe, "--probe-only", expected_code=2)
        self.call(BASE, "drain", *flags, "--source", "probe", expected_code=2)
        self.assertEqual(self.evaluate_state.read_bytes(), original)

    def test_watch_requires_selected_source_and_observes_stale_and_fresh_probe_state(self):
        evaluate = ("evaluate", "--state", self.evaluate_state, "--monitor", "edge-demo",
                    "--probe", self.probe, "--probe-only")
        watch = ("watch", "--state", self.watch_state, "--monitor", "edge-demo",
                 "--heartbeat", self.evaluate_state, "--max-age", 10, "--heartbeat-source", "probe")
        self.call(BASE, *evaluate)
        self.assertEqual(monitor_incidents.heartbeat_signal(self.evaluate_state, "edge-demo", 10, BASE),
                         "heartbeat_missing_or_invalid")
        self.assertEqual(self.call(BASE, *watch), [])
        opened, = self.call(BASE + 10, *watch)
        self.assertEqual(opened["reason"], "heartbeat_stale")
        self.assertEqual(self.call(BASE + 11, *watch), [])
        self.call(BASE + 12, *evaluate)
        recovered, = self.call(BASE + 12, *watch)
        self.assertEqual(recovered["phase"], "recovered")
        self.assertEqual(recovered["incident_id"], opened["incident_id"])

    def test_independent_outage_recovery_and_reopen_has_no_duplicate_events(self):
        self.assertEqual(self.evaluate(BASE), [])
        self.probe_results(https="unexpected_status")
        opened = self.evaluate(BASE + 1, 1)
        self.assertEqual(
            [(event["subject"], event["phase"]) for event in opened],
            [("host-health", "opened"), ("https/origin/home", "opened")],
        )
        self.probe_results(tls="expiring")
        self.assertEqual(self.evaluate(BASE + 2, 1), [])

        self.probe_results()
        self.assertEqual([event["subject"] for event in self.evaluate(BASE + 3, 1)], ["https/origin/home"])
        self.assertEqual([event["subject"] for event in self.evaluate(BASE + 4, 0)], ["host-health"])
        self.assertEqual(self.evaluate(BASE + 5, 0), [])

        reopened = self.evaluate(BASE + 6, 124)
        self.assertEqual(reopened[0]["reason"], "host_unavailable")
        events = [json.loads(line) for line in self.sink.read_text().splitlines()]
        self.assertEqual(len(events), 5)
        self.assertEqual(len({event["event_id"] for event in events}), 5)
        self.assertEqual(events[1]["incident_id"], events[2]["incident_id"])
        self.assertEqual(events[0]["incident_id"], events[3]["incident_id"])
        self.assertNotEqual(events[0]["incident_id"], events[4]["incident_id"])

    def test_healthy_hold_expires_at_absolute_deadline_and_recovers(self):
        self.approve()
        self.assertEqual(self.evaluate(BASE, 3), [])
        self.assertEqual(self.evaluate(BASE + 29, 3), [])
        expired = self.evaluate(BASE + 30, 3)
        self.assertEqual(expired[0]["reason"], "hold_expired")
        self.assertEqual(self.evaluate(BASE + 31, 3), [])
        recovered = self.evaluate(BASE + 32)
        self.assertEqual((recovered[0]["phase"], recovered[0]["incident_id"]), ("recovered", expired[0]["incident_id"]))

    def test_hold_cannot_hide_host_failure_probe_failure_or_stretch_deadline(self):
        self.approve()
        self.assertEqual(self.evaluate(BASE, 3), [])
        self.probe_results(tls="expiring")
        opened = self.evaluate(BASE + 1, 1)
        self.assertEqual([event["reason"] for event in opened], ["host_failed", "tls_expiring"])
        self.approve(start=BASE, end=BASE + 90)
        self.assertEqual(self.evaluate(BASE + 2, 1), [])
        self.assertEqual(self.evaluate(BASE + 3, 3), [])
        self.approve()
        self.assertEqual(self.evaluate(BASE + 4, 3), [])
        self.assertEqual(self.evaluate(BASE + 30, 3), [])
        self.assertEqual(len(self.evaluate(BASE + 31)), 1)
        self.probe_results()
        self.assertEqual(self.evaluate(BASE + 32)[0]["subject"], "https/origin/home")

    def test_replacing_approval_in_active_hold_opens_incident_immediately(self):
        self.approve()
        self.evaluate(BASE, 3)
        self.approve(start=BASE + 1, end=BASE + 90)
        opened = self.evaluate(BASE + 2, 3)
        self.assertEqual(opened[0]["reason"], "hold_unapproved")
        self.approve()
        self.assertEqual(self.evaluate(BASE + 3, 3), [])
        self.assertEqual(self.evaluate(BASE + 4)[0]["phase"], "recovered")
        self.assertEqual(self.evaluate(BASE + 5, 3), [])

    def test_missing_late_overlong_and_future_approvals_fail_closed(self):
        opened = self.evaluate(BASE, 3)
        self.assertEqual(opened[0]["reason"], "hold_unapproved")
        self.approve(start=BASE + 1, end=BASE + 80)
        self.assertEqual(self.evaluate(BASE + 2, 3), [])
        self.evaluate(BASE + 3)
        self.approve(start=BASE, end=BASE + 86_401)
        self.assertEqual(self.evaluate(BASE + 4, 3)[0]["reason"], "hold_unapproved")
        self.evaluate(BASE + 5)
        self.approve(start=BASE + 10, end=BASE + 80)
        self.assertEqual(self.evaluate(BASE + 6, 3)[0]["reason"], "hold_unapproved")

    def test_heartbeat_observer_detects_checker_absence_and_recovers_separately(self):
        first = self.watch(BASE)
        self.assertEqual(first[0]["reason"], "heartbeat_missing_or_invalid")
        self.assertEqual(self.watch(BASE + 1), [])
        self.probe_results(https="unreachable", tls="not_checked")
        self.evaluate(BASE + 2, 1)
        self.assertEqual(self.watch(BASE + 3)[0]["incident_id"], first[0]["incident_id"])
        self.assertEqual(self.watch(BASE + 61), [])
        stale = self.watch(BASE + 62)
        self.assertEqual(stale[0]["reason"], "heartbeat_stale")
        self.assertEqual(self.watch(BASE + 63), [])
        self.evaluate(BASE + 64, 1)
        self.assertEqual(self.watch(BASE + 65)[0]["incident_id"], stale[0]["incident_id"])

    def test_observer_refuses_future_and_wrong_checker_receipts(self):
        self.evaluate(BASE + 10)
        event = self.watch(BASE)[0]
        self.assertEqual(event["reason"], "heartbeat_future")
        self.assertEqual(self.watch(BASE + 10)[0]["phase"], "recovered")
        state = json.loads(self.evaluate_state.read_text())
        state["monitor"] = "different-checker"
        self.evaluate_state.write_text(json.dumps(state))
        self.assertEqual(self.watch(BASE + 11)[0]["reason"], "heartbeat_missing_or_invalid")

    def test_observer_rejects_invalid_evaluator_snapshots_until_a_valid_one_arrives(self):
        self.evaluate(BASE + 1)
        state = json.loads(self.evaluate_state.read_text())
        header_only = {key: state[key] for key in ("version", "mode", "monitor", "observed_at")}
        invalid_snapshots = [
            header_only,
            {**state, "version": True},
            {**state, "version": 1.0},
            {**state, "subjects": ["host-health", {"not": "a subject"}]},
            {**state, "active": {"host-health": 1}},
            {**state, "hold": [BASE + 2, BASE + 30]},
        ]
        for snapshot in invalid_snapshots:
            with self.subTest(snapshot=snapshot):
                self.evaluate_state.write_text(json.dumps(snapshot))
                self.assertEqual(
                    monitor_incidents.heartbeat_signal(self.evaluate_state, MONITOR, 60, BASE + 2),
                    "heartbeat_missing_or_invalid",
                )
        opened = self.watch(BASE + 2)
        self.assertEqual(opened[0]["reason"], "heartbeat_missing_or_invalid")
        self.evaluate_state.write_text(json.dumps(state))
        recovered = self.watch(BASE + 3)
        self.assertEqual((recovered[0]["phase"], recovered[0]["incident_id"]),
                         ("recovered", opened[0]["incident_id"]))

    def test_boolean_version_is_refused_when_continuing_a_saved_evaluation(self):
        self.evaluate(BASE)
        state = json.loads(self.evaluate_state.read_text())
        state["version"] = True
        self.evaluate_state.write_text(json.dumps(state))
        self.evaluate(BASE + 1, expected_code=2)
        self.assertIs(json.loads(self.evaluate_state.read_text())["version"], True)

    def test_busy_lock_and_backwards_clock_preserve_state(self):
        self.evaluate(BASE)
        original = self.evaluate_state.read_bytes()
        self.evaluate(BASE - 1, 0, expected_code=2)
        with self.evaluate_state.with_name("check.state.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.evaluate(BASE + 1, 0, expected_code=2)
        self.assertEqual(self.evaluate_state.read_bytes(), original)
        self.assertEqual(self.evaluate(BASE + 2), [])

    def test_atomic_state_commit_and_replay_survive_changed_input_after_report_loss(self):
        save = monitor_incidents.save_state
        self.probe_results(https="unexpected_status")
        def committed_then_lost(path, state):
            save(path, state)
            raise OSError("synthetic crash after atomic replace")
        with patch.object(monitor_incidents, "save_state", side_effect=committed_then_lost):
            self.evaluate(BASE, 1, expected_code=2)
        committed = json.loads(self.evaluate_state.read_text())
        opened = committed["pending_events"]
        self.assertEqual([(event["phase"], event["event_id"]) for event in opened],
                         [("opened", f"{MONITOR}:evaluate:1"), ("opened", f"{MONITOR}:evaluate:2")])
        self.probe_results()
        recovered = self.evaluate(BASE + 1, 0)
        self.assertEqual([event["phase"] for event in recovered], ["recovered", "recovered"])
        self.assertEqual([event["event_id"] for event in json.loads(self.evaluate_state.read_text())["pending_events"]],
                         [f"{MONITOR}:evaluate:1", f"{MONITOR}:evaluate:2", f"{MONITOR}:evaluate:3", f"{MONITOR}:evaluate:4"])
        replay = self.call(BASE + 2, "drain", "--state", self.evaluate_state, "--monitor", MONITOR)
        self.assertEqual(replay, opened + recovered)
        self.call(BASE + 3, "drain", "--state", self.evaluate_state, "--monitor", MONITOR,
                  "--ack-event", opened[0]["event_id"])
        replay_after_ack = self.call(BASE + 4, "drain", "--state", self.evaluate_state, "--monitor", MONITOR)
        self.assertEqual([event["event_id"] for event in replay_after_ack],
                         [event["event_id"] for event in opened[1:] + recovered])

    def test_atomic_replace_failure_keeps_old_state_and_changed_input_is_safe(self):
        self.probe_results(https="unexpected_status")
        with patch.object(monitor_incidents.os, "replace", side_effect=OSError("synthetic replace failure")):
            self.evaluate(BASE, 1, expected_code=2)
        self.assertFalse(self.evaluate_state.exists())
        self.probe_results()
        self.assertEqual(self.evaluate(BASE + 1, 0), [])
        state = json.loads(self.evaluate_state.read_text())
        self.assertEqual(state["sequence"], 0)
        self.assertEqual(state["pending_events"], [])

    def test_pending_queue_limit_fails_closed_and_state_must_be_private(self):
        oversized = [{"event_id": "synthetic", "payload": "x" * (4 * 1024 * 1024)}]
        with patch.object(monitor_incidents, "transitions", return_value=oversized):
            self.evaluate(BASE, 0, expected_code=2)
        self.assertFalse(self.evaluate_state.exists())
        self.evaluate(BASE)
        self.evaluate_state.chmod(0o644)
        self.evaluate(BASE + 1, expected_code=2)

    def test_watch_queue_drains_without_changing_heartbeat(self):
        opened = self.watch(BASE)
        self.assertEqual(len(opened), 1)
        args = ("drain", "--monitor", MONITOR, "--state", self.watch_state)
        self.call(BASE + 1, *args, expected_code=2)
        self.assertEqual(self.call(BASE + 1, *args, "--source", "watch"), opened)
        self.assertEqual(self.call(BASE + 2, *args, "--source", "watch",
                                   "--ack-event", opened[0]["event_id"]), [])
        self.assertEqual(self.watch(BASE + 3), [])
        self.assertFalse(self.evaluate_state.exists())

    def test_pending_event_count_limit_fails_before_state_commit(self):
        too_many = [{"event_id": f"{MONITOR}:evaluate:{index + 1}"} for index in range(4097)]
        with patch.object(monitor_incidents, "transitions", return_value=too_many):
            self.evaluate(BASE, expected_code=2)
        self.assertFalse(self.evaluate_state.exists())

    def test_large_pending_queue_survives_restart_beyond_receipt_limit(self):
        now = BASE
        self.evaluate(now)
        for index in range(45):
            now += 1
            self.probe_results(https="unexpected_status")
            self.evaluate(now, 1)
            now += 1
            self.probe_results()
            self.evaluate(now, 0)
        self.assertGreater(self.evaluate_state.stat().st_size, 16_384)
        drained = self.call(now + 1, "drain", "--state", self.evaluate_state, "--monitor", MONITOR)
        self.assertEqual(len(drained), 180)

    def test_drain_rejects_future_ack_and_malformed_events(self):
        self.evaluate(BASE, 1)
        self.call(BASE + 1, "drain", "--state", self.evaluate_state, "--monitor", MONITOR,
                  "--ack-event", f"{MONITOR}:evaluate:999", expected_code=2)
        state = json.loads(self.evaluate_state.read_text())
        state["pending_events"][0]["untrusted"] = "extra"
        self.evaluate_state.write_text(json.dumps(state))
        self.call(BASE + 2, "drain", "--state", self.evaluate_state, "--monitor", MONITOR,
                  expected_code=2)

    def test_synthetic_delivery_retries_both_queues_across_checker_recovery(self):
        self.approve(start=BASE - 1, end=BASE + 100)
        receiver = {}
        duplicate_receives = []

        def drain(state, now, source="evaluate", unavailable=False, lose_ack=False):
            events = self.call(now, "drain", "--source", source, "--state", state, "--monitor", MONITOR)
            if unavailable:
                return events
            for event in events:
                event_id = event["event_id"]
                if event_id in receiver:
                    duplicate_receives.append(event_id)
                else:
                    receiver[event_id] = event
            if lose_ack and events:
                return events
            if events:
                self.call(now + 1, "drain", "--source", source, "--state", state, "--monitor", MONITOR,
                          *[argument for event in events for argument in ("--ack-event", event["event_id"])])
            return events

        # A valid hold and passing host check do not page.
        self.assertEqual(self.evaluate(BASE, 3), [])
        self.assertEqual(drain(self.evaluate_state, BASE + 1), [])

        # The receiver is down; the route event remains in the durable checker queue.
        self.probe_results(https="unexpected_status")
        opened = self.evaluate(BASE + 2, 3)
        self.assertEqual([(event["subject"], event["phase"]) for event in opened],
                         [("https/origin/home", "opened")])
        self.assertEqual(drain(self.evaluate_state, BASE + 3, unavailable=True), opened)

        # Observer sees a stopped checker and its own queue survives a new invocation.
        observer_open = self.watch(BASE + 63)
        self.assertEqual([(event["subject"], event["phase"]) for event in observer_open],
                         [("checker-heartbeat", "opened")])
        self.assertEqual(drain(self.watch_state, BASE + 64, "watch", lose_ack=True), observer_open)
        self.assertEqual(drain(self.watch_state, BASE + 65, "watch"), observer_open)
        self.assertEqual(duplicate_receives, [observer_open[0]["event_id"]])

        # Checker returns; both independent queues report recovery and are acknowledged.
        self.probe_results()
        recovered = self.evaluate(BASE + 66, 3)
        self.assertEqual([event["phase"] for event in recovered], ["recovered"])
        self.assertEqual(drain(self.evaluate_state, BASE + 67), opened + recovered)
        observer_recovered = self.watch(BASE + 68)
        self.assertEqual([event["phase"] for event in observer_recovered], ["recovered"])
        self.assertEqual(drain(self.watch_state, BASE + 69, "watch"), observer_recovered)

        # A later outage is one new incident; repeated observations do not duplicate it.
        self.probe_results(https="unexpected_status")
        reopened = self.evaluate(BASE + 70, 3)
        self.assertEqual([(event["subject"], event["phase"]) for event in reopened],
                         [("https/origin/home", "opened")])
        self.assertNotEqual(opened[0]["incident_id"], reopened[0]["incident_id"])
        self.assertEqual(self.evaluate(BASE + 71, 3), [])
        self.assertEqual(drain(self.evaluate_state, BASE + 72), reopened)
        self.assertEqual(len(receiver), 5)
        self.assertTrue(all(event["subject"] != "host-health" for event in receiver.values()))

    def test_missing_known_check_has_one_incident_and_recovers_when_check_returns(self):
        self.assertEqual(self.evaluate(BASE), [])
        self.probe.write_text("[]")
        missing = self.evaluate(BASE + 1)[0]
        self.assertEqual((missing["subject"], missing["reason"]), ("https/origin/home", "probe_observation_missing"))
        self.assertEqual(self.evaluate(BASE + 2), [])
        self.probe_results(https="unexpected_status")
        self.assertEqual(self.evaluate(BASE + 3), [])
        self.probe.write_text("[]")
        self.assertEqual(self.evaluate(BASE + 4), [])
        self.probe_results()
        recovered = self.evaluate(BASE + 5)[0]
        self.assertEqual((recovered["phase"], recovered["incident_id"]), ("recovered", missing["incident_id"]))

    def test_malformed_receipt_preserves_incidents_and_does_not_hide_host_failure(self):
        self.probe_results(https="unexpected_status")
        route = self.evaluate(BASE)[0]
        self.probe_results(https=PRIVATE)
        new = self.evaluate(BASE + 1, 1)
        self.assertEqual([event["subject"] for event in new], ["host-health", "probe-input"])
        self.assertEqual(new[1]["reason"], "probe_receipt_missing_or_invalid")
        self.probe.unlink()
        self.assertEqual(self.evaluate(BASE + 2, 1), [])
        self.probe_results()
        recovered = self.evaluate(BASE + 3, 1)
        self.assertEqual([event["phase"] for event in recovered], ["recovered", "recovered"])
        self.assertEqual(recovered[0]["incident_id"], route["incident_id"])

    def test_added_check_alerts_on_inventory_change_without_disclosing_new_identifier(self):
        self.assertEqual(self.evaluate(BASE), [])
        original = json.loads(self.probe.read_text())[0]
        self.probe.write_text(json.dumps([original, {**original, "id": PRIVATE}]))
        opened = self.evaluate(BASE + 1)
        self.assertEqual([(event["subject"], event["reason"]) for event in opened],
                         [("probe-input", "probe_inventory_changed")])
        self.assertEqual(self.evaluate(BASE + 2), [])
        self.probe_results()
        self.assertEqual(self.evaluate(BASE + 3)[0]["incident_id"], opened[0]["incident_id"])

    def test_command_line_evaluator_accepts_probe_result_and_uses_safe_output(self):
        run = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "tools" / "monitor_incidents.py"), "evaluate",
                "--monitor", MONITOR, "--state", str(self.evaluate_state),
                "--probe", str(self.probe), "--health-exit", "1",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        self.assertEqual(json.loads(run.stdout)["events"][0]["subject"], "host-health")


    def test_transient_observer_opens_recovers_and_reopens_once(self):
        heartbeat = self.scratch.resolve() / "checker.state"
        incidents = self.scratch.resolve() / "watch.state"
        args = type("Args", (), {"heartbeat_state": heartbeat, "incidents_state": incidents,
                                  "monitor": MONITOR, "pair_run": "a" * 32,
                                  "not_before": BASE, "expires_at": BASE + 100, "max_age": 10})()
        self.assertEqual(monitor_observer.evaluate(args, now=BASE + 1), {"status": "missing", "events": 1})
        self.assertEqual(monitor_observer.evaluate(args, now=BASE + 2), {"status": "missing", "events": 0})
        receipt = {"schema": 1, "monitor": MONITOR, "pair_run": "a" * 32,
                   "sequence": 1, "observed_at": BASE + 3}
        monitor_heartbeat.accept_heartbeat(heartbeat, receipt, monitor=MONITOR, pair_run="a" * 32,
                                           not_before=BASE, expires_at=BASE + 100, now=BASE + 3)
        self.assertEqual(monitor_observer.evaluate(args, now=BASE + 4), {"status": "fresh", "events": 1})
        self.assertEqual(monitor_observer.evaluate(args, now=BASE + 14), {"status": "stale", "events": 1})
        args.pair_run = "b" * 32
        with self.assertRaises(ValueError):
            monitor_observer.evaluate(args, now=BASE + 15)

    def test_transient_observer_does_not_page_outside_approved_window(self):
        args = type("Args", (), {"heartbeat_state": self.scratch.resolve() / "checker.state",
                                  "incidents_state": self.scratch.resolve() / "watch.state", "monitor": MONITOR,
                                  "pair_run": "c" * 32, "not_before": BASE + 10,
                                  "expires_at": BASE + 20, "max_age": 5})()
        self.assertEqual(monitor_observer.evaluate(args, now=BASE), {"status": "not_started", "events": 0})
        self.assertEqual(monitor_observer.evaluate(args, now=BASE + 20), {"status": "expired", "events": 0})
        self.assertFalse(args.incidents_state.exists())


FAKE_SYSTEMCTL = """#!{python}
import json, sys
states = json.load(open({states!r}))
if sys.argv[1] == "show":
    print(states.get(sys.argv[-1].removesuffix(".service"), "inactive"))
else:
    for name, state in states.items():
        if state == "failed":
            print(name + ".service loaded failed failed synthetic")
"""


class UnitCycleTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.states = self.root / "states.json"
        self.state = self.root / "check.state"
        self.systemctl = self.root / "systemctl"
        self.systemctl.write_text(FAKE_SYSTEMCTL.format(python=sys.executable, states=str(self.states)))
        self.systemctl.chmod(0o700)

    def cycle(self, states, units=("nginx", "keycloak")):
        self.states.write_text(json.dumps(states))
        arguments = ["--monitor", "app", "--state", str(self.state), "--systemctl", str(self.systemctl)]
        for unit in units:
            arguments += ["--unit", unit]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(monitor_units.main(arguments), 0)
        return sorted(line for line in output.getvalue().splitlines() if "unit/" in line)

    def test_each_unit_opens_and_recovers_once(self):
        healthy = {"nginx": "active", "keycloak": "active"}
        self.assertEqual(self.cycle(healthy), [])
        down = {"nginx": "inactive", "keycloak": "active"}
        self.assertEqual(self.cycle(down), ["opened unit/nginx unit_inactive"])
        self.assertEqual(self.cycle(down), [])
        self.assertEqual(self.cycle(healthy), ["recovered unit/nginx healthy"])
        self.assertEqual(
            self.cycle({"nginx": "active", "keycloak": "failed"}),
            ["opened unit/failed-units unit_failed", "opened unit/keycloak unit_failed"],
        )

    def test_unit_dropped_from_the_list_stays_visible(self):
        self.cycle({"nginx": "active", "keycloak": "active"})
        self.assertEqual(
            self.cycle({"nginx": "active"}, units=("nginx",)),
            ["opened unit/keycloak unit_observation_missing"],
        )

    def test_receiver_accepts_the_queued_unit_events(self):
        self.cycle({"nginx": "inactive", "keycloak": "active"})
        events = [e for e in json.loads(self.state.read_text())["pending_events"] if e["subject"].startswith("unit/")]
        token = b"a" * 32
        receipt = monitor_receive.accept_once(
            json.dumps({"schema": 1, "monitor": "app", "source": "evaluate", "events": events}).encode(),
            "Bearer " + token.decode(), token=token, monitor="app", source="evaluate",
            database=self.root / "events.sqlite",
        )
        self.assertEqual(receipt["acceptedEventIds"], [event["event_id"] for event in events])
        forged = [dict(events[0], reason="host_failed")]
        with self.assertRaises(monitor_receive.ReceiveError):
            monitor_receive.accept_once(
                json.dumps({"schema": 1, "monitor": "app", "source": "evaluate", "events": forged}).encode(),
                "Bearer " + token.decode(), token=token, monitor="app", source="evaluate",
                database=self.root / "other.sqlite",
            )

    def test_delivery_is_attempted_when_evaluation_fails(self):
        self.state.write_text("{}")
        self.state.chmod(0o600)
        config = self.root / "delivery.json"
        config.write_text("{}")
        self.states.write_text("{}")
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            code = monitor_units.main(["--monitor", "app", "--state", str(self.state), "--unit", "nginx",
                                       "--systemctl", str(self.systemctl), "--delivery-config", str(config)])
        self.assertEqual(code, 2)
        self.assertIn("delivery failed", errors.getvalue())

    def test_more_units_than_probe_checks(self):
        units = [f"svc-{index}" for index in range(12)]
        self.assertEqual(self.cycle({unit: "active" for unit in units}, units=units), [])
        self.assertEqual(self.cycle({}, units=units)[:1], ["opened unit/svc-0 unit_inactive"])

    def test_evaluator_still_requires_probe_and_health_without_units(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(monitor_incidents.main(
                ["evaluate", "--monitor", "app", "--state", str(self.state), "--health-exit", "0"]), 2)


class BoundedQueueTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "check.state"
        self.units = self.root / "units.json"

    def cycle(self, state):
        self.units.write_text(json.dumps([{"unit": f"svc-{i}", "state": state} for i in range(20)]))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(monitor_incidents.main([
                "evaluate", "--monitor", "app", "--state", str(self.state), "--units", str(self.units),
                "--bounded-queue"]), 0)
        return json.loads(output.getvalue())

    def test_queue_stays_bounded_reports_itself_and_keeps_journalling(self):
        with patch.object(monitor_incidents, "BACKLOG_ALERT", 50), patch.object(monitor_incidents, "QUEUE_LIMIT", 100):
            self.assertFalse(self.cycle("inactive")["queue"]["backlog"])
            for index in range(12):
                last = self.cycle("active" if index % 2 == 0 else "inactive")
                # Every transition is still reported after the queue is full.
                self.assertGreaterEqual(len(last["events"]), 20)
            self.assertEqual(last["queue"]["pending"], 100)
            self.assertGreater(last["queue"]["dropped"], 0)
            self.assertTrue(last["queue"]["backlog"])
        state = json.loads(self.state.read_text())
        self.assertIn("monitor-backlog", state["active"])
        monitor_incidents.validate_state(state, "evaluate", "app")

    def test_trimming_keeps_the_event_of_an_incident_that_is_still_open(self):
        state = monitor_incidents.load_state(self.state, "evaluate", "app", BASE)
        state["subjects"] = sorted(state["subjects"] + ["unit/early", "unit/flapping"])
        monitor_incidents.record_observation(self.state, state, {"unit/early": "unit_failed"}, BASE, limit=4)
        for index in range(20):
            monitor_incidents.record_observation(
                self.state, state, {"unit/flapping": None if index % 2 else "unit_failed"}, BASE + index + 1, limit=4)
        self.assertEqual(len(state["pending_events"]), 4)
        self.assertEqual(state["pending_events"][0]["subject"], "unit/early")


class SinkTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / "tokens").mkdir()
        (root / "tokens" / "app").write_text("a" * 32 + "\n")
        (root / "state").mkdir(mode=0o700)
        self.received = root / "received"
        self.broken = root / "broken"
        notify = root / "notify"
        notify.write_text(f"#!/bin/sh\ntest ! -e {self.broken} && {{ cat; echo; }} >>{self.received}\n")
        notify.chmod(0o700)
        self.sink = monitor_sink.Sink(root / "tokens", root / "state", 60, str(notify))
        self.auth = "Bearer " + "a" * 32

    def delivered(self):
        if not self.received.exists():
            return []
        return [(e["subject"], e["phase"]) for e in map(json.loads, self.received.read_text().splitlines())]

    def test_silence_alerts_recovers_and_retries_the_destination(self):
        now = int(time.time())
        self.sink.check(started=now, now=now)
        self.assertEqual(self.delivered(), [])
        self.assertEqual(self.sink.accept(monitor_sink.deliver.HEARTBEAT_PATH, self.auth,
                                          b'{"schema":1,"monitor":"app"}'), {"schema": 1, "accepted": True})
        self.sink.check(now=now)
        self.assertEqual(self.delivered(), [])
        self.broken.write_text("")
        self.sink.check(now=now + 600)
        self.assertEqual(self.delivered(), [])
        self.broken.unlink()
        self.sink.check(now=now + 601)
        self.assertEqual(self.delivered(), [("checker-heartbeat", "opened")])

    def test_one_broken_host_or_event_does_not_silence_the_others(self):
        (self.sink.tokens / "bpp").write_text("b" * 32 + "\n")
        now = int(time.time())
        (self.sink.state / "app.watch").write_text("not json")
        self.sink.check(now=now)
        self.assertEqual(self.delivered(), [("checker-heartbeat", "opened")])

    def test_restarted_observer_gives_a_window_before_calling_a_host_stale(self):
        now = int(time.time())
        (self.sink.state / "app.heartbeat").write_text(str(now - 3600))
        self.sink.check(started=now, now=now)
        self.assertEqual(self.delivered(), [])
        self.sink.check(started=now, now=now + 61)
        self.assertEqual(self.delivered(), [("checker-heartbeat", "opened")])

    def test_an_idle_client_does_not_block_the_listener(self):
        root = self.sink.state.parent
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost", "-keyout", root / "key", "-out", root / "cert"],
                       check=True, capture_output=True)
        listener = monitor_sink.server(self.sink, ("127.0.0.1", 0), root / "cert", root / "key")
        threading.Thread(target=listener.serve_forever, daemon=True).start()
        self.addCleanup(listener.server_close)
        self.addCleanup(listener.shutdown)
        port = listener.server_address[1]
        with socket.create_connection(("127.0.0.1", port)):
            connection = http.client.HTTPSConnection(
                "localhost", port, timeout=5, context=ssl.create_default_context(cafile=str(root / "cert")))
            connection.request("POST", monitor_sink.deliver.HEARTBEAT_PATH, b'{"schema":1,"monitor":"app"}',
                               {"Authorization": self.auth})
            self.assertEqual(connection.getresponse().status, 200)
            connection.close()

    def test_rejects_unknown_credentials_and_other_identities(self):
        for authorization, body in ((None, b"{}"), ("Bearer " + "b" * 32, b"{}"),
                                    (self.auth, b'{"schema":1,"monitor":"relay"}')):
            with self.assertRaises(monitor_receive.ReceiveError):
                self.sink.accept(monitor_sink.deliver.HEARTBEAT_PATH, authorization, body)


if __name__ == "__main__":
    unittest.main()
