"""Exercise credential and process boundaries with synthetic API and Pulumi programs."""

import hashlib
import json
import os
import resource
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_provider_transport as transport


RUN = "d" * 32
TOKEN = b"synthetic-provider-credential-789"
TOKEN_SHA = hashlib.sha256(TOKEN).hexdigest()
SYNTHETIC_PULUMI = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
action = args[0]
env = os.environ
marker = Path("fixture-mode").read_text()
if action in ("preview", "up"):
    assert len(env["HCLOUD_TOKEN"]) > 16
    assert "HTTP_PROXY" not in env and "PULUMI_ACCESS_TOKEN" not in env
else:
    assert "HCLOUD_TOKEN" not in env
if marker == "preview":
    assert action == "preview"
    print(json.dumps({"preview": True, "localBackend": env["PULUMI_BACKEND_URL"].startswith("file:///")}))
elif marker == "local-stack":
    assert args[:2] in (["stack", "init"], ["stack", "output"])
    if args[1] == "output":
        print(json.dumps({"localOutput": True}))
elif marker == "credential":
    print(env["HCLOUD_TOKEN"])
    sys.exit(1)
elif marker == "bad-artifact":
    phase = args[args.index("--stack") + 1]
    Path(f"Pulumi.{phase}.yaml").write_text(env["HCLOUD_TOKEN"])
elif marker == "failure":
    target = args[args.index("--target") + 1]
    print(json.dumps({"diagnosticEvent": {"severity": "error", "urn": target,
                                         "message": "synthetic noise (resource_unavailable)"}}))
    sys.exit(10)
elif marker == "wait":
    import signal, subprocess, time
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"])
    def stop(*_):
        child.terminate()
        child.wait(timeout=2)
        sys.exit(1)
    signal.signal(signal.SIGTERM, stop)
    Path("pids.tmp").write_text(f"{os.getpid()} {child.pid}")
    Path("pids.tmp").replace("pids")
    time.sleep(8)
"""


class TestTransport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.run = root / RUN
        self.run.mkdir(mode=0o700)
        self.credential = root / "credential"
        self.credential.write_bytes(TOKEN + b"\n")
        self.credential.chmod(0o600)
        self.binary = root / "synthetic-pulumi"
        self.binary.write_text(f"#!{sys.executable}\n" + SYNTHETIC_PULUMI)
        self.binary.chmod(0o700)
        self.project = self.run / "project/rehearsal-create"
        self.project.mkdir(mode=0o700, parents=True)
        self.stage = self.run / "foundation"
        for path in (self.stage, self.stage / "backend", self.stage / "pulumi-home"):
            path.mkdir(mode=0o700)
        transport.lease.write_private(self.stage / "passphrase.json", {"value": "fixture passphrase"})
        self.env = {"PULUMI_EXPERIMENTAL": "true", "PULUMI_HOME": str(self.stage / "pulumi-home"),
                    "PULUMI_BACKEND_URL": (self.stage / "backend").as_uri(), "PULUMI_SKIP_UPDATE_CHECK": "true",
                    "PULUMI_CONFIG_PASSPHRASE": "fixture passphrase",
                    "TERRACE_REHEARSAL_INPUT": str(self.run / "foundation-input.json")}
        self.targets = transport.apply.phase_targets("foundation", RUN)
        self.fixed = ["--stack", "foundation", "--non-interactive", "--suppress-outputs", "--suppress-permalink",
                      *(flag for urn in self.targets for flag in ("--target", urn))]
        self.preview = ["preview", *self.fixed, "--json", "--show-secrets=false", "--save-plan",
                        str(self.stage / "plan.json")]
        self.up = ["up", *self.fixed, "--yes", "--skip-preview", "--json", "--show-secrets=false", "--plan",
                   str(self.stage / "plan.json")]
        self.failure = self.run / "foundation-apply-failure.json"

    def adapter(self, cancelled=lambda: False, seconds=60):
        return transport.ProviderTransport(self.run, self.credential, TOKEN_SHA, pulumi_binary=self.binary,
                                           tool_path="/usr/bin:/bin", deadline=time.monotonic() + seconds,
                                           cancelled=cancelled)

    def mode(self, value):
        (self.project / "fixture-mode").write_text(value)

    def test_http_operations_use_the_approved_credential_and_fixed_api_methods(self):
        class FakeApi:
            def __init__(self, token):
                assert token == TOKEN.decode()

            def inventory(self):
                return {"servers": [{"id": 7}]}

            def get(self, kind, rid):
                return {"kind": kind, "id": rid}

            def delete(self, kind, rid):
                return 20 if kind == "servers" and rid == 7 else None

            def action_status(self, aid):
                return "success" if aid == 20 else "error"

            def detach(self, firewall_id, server_ids):
                return {"firewall": firewall_id, "servers": server_ids, "httpStatus": 201}

        with patch.object(transport.lease, "Api", FakeApi):
            adapter = self.adapter()
            self.assertEqual(adapter.credential_sha256, TOKEN_SHA)
            self.assertEqual(adapter.inventory(), {"servers": [{"id": 7}]})
            self.assertEqual(adapter.get("servers", 7), {"kind": "servers", "id": 7})
            self.assertEqual(adapter.delete("servers", 7), 20)
            self.assertEqual(adapter.action_status(20), "success")
            self.assertEqual(adapter.detach(8, [7]), {"firewall": 8, "servers": [7], "httpStatus": 201})
            with self.assertRaises(transport.lease.Rejected):
                adapter.delete("images", 7)
            self.assertIsNone(adapter._api_pid)

    def test_credential_drift_and_wrapped_provider_errors_stay_private(self):
        original = self.adapter()
        self.credential.write_bytes(b"different-approved-project-456")
        with patch.object(transport.lease, "Api", side_effect=AssertionError("unexpected network")):
            with self.assertRaisesRegex(transport.lease.Rejected, "differs"):
                original.inventory()
            with self.assertRaisesRegex(transport.lease.Rejected, "differs"):
                original.credential_sha256
        self.credential.write_bytes(TOKEN)

        class FakeApi:
            def __init__(self, token):
                self.token = token

            def get(self, *_args):
                return {"providerOutput": self.token}

            def inventory(self):
                raise transport.lease.Retryable(self.token)

        with patch.object(transport.lease, "Api", FakeApi):
            with self.assertRaisesRegex(transport.lease.Rejected, "^provider response rejected$"):
                original.get("servers", 7)
            with self.assertRaisesRegex(transport.lease.Retryable, "^provider request retryable$"):
                original.inventory()

    def test_http_deadline_and_cancellation_reap_the_request_child(self):
        marker = self.run / "api-pid"

        class HangingApi:
            def __init__(self, _token):
                pass

            def inventory(self):
                marker.write_text(str(os.getpid()))
                time.sleep(8)

        with patch.object(transport.lease, "Api", HangingApi), patch.object(transport, "INVENTORY_SECONDS", 0.45):
            for stop, exception in ((lambda: False, transport.lease.Retryable), (marker.exists, InterruptedError)):
                with self.subTest(exception=exception):
                    marker.unlink(missing_ok=True)
                    adapter = self.adapter(stop)
                    with self.assertRaises(exception):
                        adapter.inventory()
                    self.assertIsNone(adapter._api_pid)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(marker.read_text()), 0)

    def test_a_detach_that_times_out_counts_as_asked(self):
        class HangingApi:
            def __init__(self, _token):
                pass

            def detach(self, *_args):
                time.sleep(8)

        with patch.object(transport.lease, "Api", HangingApi), patch.object(transport, "REQUEST_SECONDS", 0.45):
            self.assertEqual(self.adapter().detach(8, [7]), {"httpStatus": None, "response": "", "actions": []})

    def bound(self, action, cancelled=lambda: False):
        adapter = self.adapter(cancelled, seconds=480)
        with patch.object(transport.guard, "verify_writer_identity", return_value="fixture.service"), \
                patch.object(transport.guard.timer, "read_property", return_value=str(int(time.monotonic() * 1000000))):
            adapter.bind_writer("foundation", action)
        return adapter

    def test_writer_deadline_clamps_and_rejects_late_or_unbound_mutations(self):
        with patch.object(transport.time, "monotonic", return_value=1000):
            adapter = self.bound("create")
            self.assertEqual(adapter.deadline, 1222)
            adapter.check_create_budget("foundation")
            with self.assertRaises(transport.lease.Rejected):
                adapter.check_create_budget("replacement")
            with self.assertRaises(transport.lease.Rejected):
                self.adapter().check_create_budget("foundation")
            with self.assertRaises(transport.lease.Rejected):
                adapter.bind_writer("foundation", "create")
        with patch.object(transport.time, "monotonic", return_value=1075):
            with self.assertRaisesRegex(transport.lease.Rejected, "deadline"):
                adapter.check_create_budget("foundation")
        with patch.object(transport.guard, "verify_writer_identity", return_value="fixture.service"):
            for stamp in ("", "0", "-1", "never", "999999999999999999"):
                with patch.object(transport.guard.timer, "read_property", return_value=stamp):
                    with self.assertRaises(transport.lease.Rejected):
                        self.adapter().bind_writer("foundation", "create")

    def test_update_leaves_time_to_read_output_inventory_and_record_receipt(self):
        adapter = self.bound("create")
        with patch.object(transport, "read_pipe", return_value=b"") as read, \
                patch.object(transport.subprocess, "Popen") as child, patch.object(adapter.runner, "stop", return_value=True):
            launches = []
            child.side_effect = lambda *a, **kw: launches.append("launch") or child.return_value
            adapter._pulumi_child(self.project, self.up, {}, 170, lambda: launches.append("dispatch"))
            self.assertEqual(launches, ["dispatch", "launch"])
            cutoff = read.call_args.args[2]
            self.assertLessEqual(cutoff + 25 + 15 + 5 + 15 + 25 + 75 + 2, adapter.deadline)
            child.return_value.stdout.close.assert_called_once()

    def test_final_unit_check_consuming_budget_leaves_no_dispatch(self):
        clock = [1000.0]
        def slow_unit(*args):
            clock[0] += 2

        with patch.object(transport.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(transport.apply, "require_run_unit", side_effect=slow_unit), \
                patch.object(transport.subprocess, "Popen") as child:
            adapter = self.bound("create")
            clock[0] += 14
            adapter.check_create_budget("foundation")
            journal = []
            with self.assertRaisesRegex(transport.lease.Rejected, "deadline"):
                adapter.pulumi(self.project, self.env, self.up, seconds=170, failure_receipt=self.failure,
                               targets=self.targets, dispatch=lambda: journal.append("dispatched"))
            self.assertEqual(journal, [])
            child.assert_not_called()

    def test_updates_require_a_successful_journal_before_launch(self):
        def reject():
            raise OSError("write failed")

        with patch.object(transport.apply, "require_run_unit"), patch.object(transport.subprocess, "Popen") as child:
            for callback, error in ((None, transport.lease.Rejected), (reject, OSError)):
                with self.assertRaises(error):
                    self.bound("create").pulumi(self.project, self.env, self.up, seconds=170,
                                                failure_receipt=self.failure, targets=self.targets, dispatch=callback)
            child.assert_not_called()

    def test_pulumi_uses_exact_unit_scoped_arguments_and_minimal_environment(self):
        self.mode("preview")
        adapter = self.bound("preview")
        with patch.object(transport.apply, "require_run_unit") as unit:
            result = adapter.pulumi(self.project, self.env, self.preview, seconds=4, output=True)
            self.assertEqual(result, {"preview": True, "localBackend": True})
            unit.assert_called_once_with(RUN, "foundation", "preview")
        with patch.object(transport.apply, "require_run_unit", side_effect=transport.lease.Rejected("wrong unit")):
            with self.assertRaisesRegex(transport.lease.Rejected, "wrong unit"):
                adapter.pulumi(self.project, self.env, self.preview, seconds=4, output=True)
        with patch.object(transport.apply, "require_run_unit") as unit:
            for args, env in ((self.preview + ["--logtostderr"], self.env),
                              (self.preview, dict(self.env, HTTP_PROXY="untrusted")),
                              (self.preview, dict(self.env, PULUMI_BACKEND_URL="https://example.invalid"))):
                with self.assertRaises(transport.lease.Rejected):
                    adapter.pulumi(self.project, env, args, seconds=4, output=True)
            unit.assert_not_called()

    def test_pulumi_local_stack_commands_receive_no_token(self):
        self.mode("local-stack")
        adapter = self.bound("preview")
        with patch.object(transport.apply, "require_run_unit") as unit:
            adapter.pulumi(self.project, self.env, ["stack", "init", "foundation", "--non-interactive"], seconds=4)
            result = self.bound("create").pulumi(self.project, self.env, ["stack", "output", "owned", "--stack", "foundation",
                                                            "--json", "--non-interactive"], seconds=4, output=True)
            self.assertEqual(result, {"localOutput": True})
            self.assertEqual([entry.args for entry in unit.call_args_list],
                             [(RUN, "foundation", "preview"), (RUN, "foundation", "create")])

    def test_pulumi_failure_receipt_has_only_scoped_diagnostics(self):
        self.mode("failure")
        adapter = self.bound("create")
        with patch.object(transport.apply, "require_run_unit") as unit:
            with self.assertRaisesRegex(transport.lease.Rejected, "Pulumi command failed"):
                adapter.pulumi(self.project, self.env, self.up, seconds=4, failure_receipt=self.failure,
                               targets=self.targets, dispatch=lambda: None)
            unit.assert_called_once_with(RUN, "foundation", "create")
        self.assertEqual(json.loads(self.failure.read_text()), {"exitStatus": 10, "outputExceeded": False,
                                                               "errors": [{"resource": "key",
                                                                           "code": "resource_unavailable"}]})

    def test_emitted_credential_never_enters_failure_receipt_or_return_value(self):
        adapter = self.bound("create")
        with patch.object(transport.apply, "require_run_unit"):
            self.mode("credential")
            with self.assertRaisesRegex(transport.lease.Rejected, "unencrypted") as caught:
                adapter.pulumi(self.project, self.env, self.up, seconds=4, failure_receipt=self.failure,
                               targets=self.targets, dispatch=lambda: None)
            self.assertNotIn(TOKEN.decode(), str(caught.exception))
            self.assertFalse(self.failure.exists())
            self.mode("bad-artifact")
            adapter = self.bound("preview")
            with self.assertRaisesRegex(transport.lease.Rejected, "unencrypted"):
                adapter.pulumi(self.project, self.env, self.preview, seconds=4, output=True)

    def test_pulumi_cancellation_and_timeout_reap_group(self):
        self.mode("wait")
        markers = self.project / "pids"
        read_pipe = transport.read_pipe

        def after_start(fd, poll, deadline, cancelled, limit):
            # Start the test deadline only once both real PIDs and the TERM handler exist.
            while not markers.exists():
                self.assertIsNone(poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.01)
            return read_pipe(fd, poll, time.monotonic() + 0.2, cancelled, limit)

        with patch.object(transport.apply, "require_run_unit"), patch.object(transport, "read_pipe", after_start):
            for stop, exception in ((lambda: False, transport.lease.Rejected), (markers.exists, InterruptedError)):
                with self.subTest(exception=exception):
                    markers.unlink(missing_ok=True)
                    adapter = self.bound("preview", stop)
                    with self.assertRaises(exception) as raised:
                        adapter.pulumi(self.project, self.env, self.preview, seconds=6, output=True)
                    if exception is transport.lease.Rejected:
                        self.assertIn("exceeded its deadline", str(raised.exception))
                    for pid in map(int, markers.read_text().split()):
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)
                    self.assertEqual(adapter.runner.leftovers, [])

    def test_no_budget_or_core_limit_refuses_before_pulumi_guard(self):
        with patch.object(transport.apply, "require_run_unit") as unit:
            with self.assertRaisesRegex(transport.lease.Rejected, "deadline"):
                self.adapter(seconds=1).pulumi(self.project, self.env, self.preview, seconds=4, output=True)
            unit.assert_not_called()
        with patch.object(transport.resource, "getrlimit", return_value=(1000, 1000)):
            with self.assertRaisesRegex(transport.lease.Rejected, "core dumps"):
                self.adapter().credential_sha256


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, resource.getrlimit(resource.RLIMIT_CORE)[1]))
    unittest.main()
