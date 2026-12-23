"""Safety checks for the standalone synthetic upgrade driver."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
PROGRAM = ROOT / "platform/windmill-functional/upgrade.py"
sys.path.insert(0, str(ROOT / "platform/windmill"))
spec = importlib.util.spec_from_file_location("upgrade", PROGRAM)
upgrade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(upgrade)


class UpgradeGuards(unittest.TestCase):
    def test_shutdown_accepts_clean_or_term_and_always_checks_removal(self):
        for state in ("exited 0 false", "exited 143 false", "exited 137 false",
                      "exited 0 true", "running 0 false", "invalid"):
            with self.subTest(state=state), patch.object(upgrade, "command") as command, \
                    patch.object(upgrade, "candidate_ports", return_value=set()) as ports:
                command.side_effect = [Mock(stdout="true"), Mock(), Mock(stdout=state),
                                       Mock(), Mock(returncode=1)]
                if state in ("exited 0 false", "exited 143 false"):
                    upgrade.stop_candidate(upgrade.SERVER, upgrade.PORT)
                else:
                    with self.assertRaises(RuntimeError):
                        upgrade.stop_candidate(upgrade.SERVER, upgrade.PORT)
                self.assertEqual(command.call_args_list[3].args,
                                 ("podman", "rm", "--force", "--ignore", upgrade.SERVER))
                ports.assert_called_once_with(upgrade.PORT)

    def test_shutdown_timeout_still_removes_the_exact_candidate(self):
        with patch.object(upgrade, "command") as command, \
                patch.object(upgrade, "candidate_ports", return_value=set()) as ports:
            command.side_effect = [Mock(stdout="true"), subprocess.TimeoutExpired("podman", 40),
                                   Mock(), Mock(returncode=1)]
            with self.assertRaises(subprocess.TimeoutExpired):
                upgrade.stop_candidate(upgrade.WORKER, upgrade.PORT + 1)
            self.assertEqual(command.call_args_list[2].args,
                             ("podman", "rm", "--force", "--ignore", upgrade.WORKER))
            ports.assert_called_once_with(upgrade.PORT + 1)

    def test_provider_gap_is_measured_not_inferred_from_retained_accounts(self):
        empty = {"oauth": [], "saml": None, "auto_login": None}
        call = Mock(return_value=(200, json.dumps(empty).encode()))
        with patch.object(upgrade.http.client, "HTTPConnection") as http:
            connection = http.return_value
            connection.getresponse.return_value = Mock(status=404, read=Mock(return_value=b""),
                                                       getheader=Mock(return_value=None))
            upgrade.check_candidate_login_gap(call)
            self.assertEqual([request.args for request in connection.request.call_args_list], [
                ("GET", "/api/oauth/login/keycloak"),
                ("POST", "/api/oauth/login_callback/keycloak"),
            ])
            self.assertEqual([request.kwargs["headers"] for request in connection.request.call_args_list], [
                {}, {"Content-Type": "application/json"},
            ])
            self.assertEqual(connection.close.call_count, 2)
        call.assert_called_once_with("GET", "/oauth/list_logins")
        for status, payload in ((500, empty), (200, {}), (200, {**empty, "oauth": [{"type": "keycloak"}]}),
                                (200, {**empty, "saml": "other"}), (200, {**empty, "auto_login": "enabled"})):
            with self.subTest(status=status, payload=payload), self.assertRaises(AssertionError):
                upgrade.check_candidate_login_gap(Mock(return_value=(status, json.dumps(payload).encode())))

    def test_provider_gap_refuses_active_routes_redirects_cookies_and_spa_fallback(self):
        call = Mock(return_value=(200, b'{"oauth":[],"saml":null,"auto_login":null}'))
        for status, headers, body in (
            (401, {}, b""), (303, {"Location": "/login"}, b""),
            (404, {"Location": "/login"}, b""), (404, {"Set-Cookie": "fixture"}, b""),
            (200, {}, b"<!doctype html>"), (404, {}, b"unexpected"),
        ):
            with self.subTest(status=status, headers=headers, body=body), \
                    patch.object(upgrade.http.client, "HTTPConnection") as http:
                clean = Mock(status=404, read=Mock(return_value=b""), getheader=Mock(return_value=None))
                refused = Mock(status=status, read=Mock(return_value=body), getheader=Mock(side_effect=headers.get))
                http.return_value.getresponse.side_effect = [clean, refused]
                with self.assertRaises(AssertionError):
                    upgrade.check_candidate_login_gap(call)
                self.assertEqual(http.return_value.close.call_count, 2)

    def test_runtime_smoke_is_ephemeral_restricted_and_uses_guest_ca(self):
        with patch.object(upgrade, "MARKER") as marker, \
                patch.object(upgrade.os, "geteuid", return_value=0), \
                patch.object(upgrade, "command", side_effect=[
                    subprocess.CompletedProcess([], 1),
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 1),
                    subprocess.CompletedProcess([], 1),
                ]) as command:
            marker.read_bytes.return_value = b"synthetic-windmill-upgrade-v1\0"
            upgrade.runtime_tools_smoke("terrace/windmill:fixture")
        run_args = command.call_args_list[1].args
        self.assertIn("--rm", run_args)
        self.assertIn("--pull=never", run_args)
        self.assertIn("--network=host", run_args)
        self.assertIn("--user=44123:44123", run_args)
        self.assertIn("--cap-drop=ALL", run_args)
        self.assertIn("--volume=/etc/ssl/certs/ca-certificates.crt:/tmp/terrace-guest-ca.pem:ro", run_args)
        script = run_args[-1]
        for expected in ("OpenSSL 3.5.10", "--resolve windmill.terrace.invalid:443:127.0.0.1",
                         "--cacert /tmp/terrace-guest-ca.pem", "502|503", "flock -n"):
            self.assertIn(expected, script)
        self.assertEqual(command.call_args_list[1].kwargs["timeout"], 45)

    def test_runtime_smoke_removes_exact_container_after_timeout(self):
        calls = []
        def fake(*args, **kwargs):
            calls.append(args)
            if args[:3] == ("podman", "container", "exists"):
                exists_checks = sum(call[:3] == ("podman", "container", "exists") for call in calls)
                return subprocess.CompletedProcess(args, 1 if exists_checks == 1 else 0 if exists_checks == 2 else 1)
            if args[:2] in (("podman", "stop"), ("podman", "rm")):
                return subprocess.CompletedProcess(args, 0)
            raise subprocess.TimeoutExpired(args, 45)
        with patch.object(upgrade, "MARKER") as marker, \
                patch.object(upgrade.os, "geteuid", return_value=0), \
                patch.object(upgrade, "command", side_effect=fake):
            marker.read_bytes.return_value = b"synthetic-windmill-upgrade-v1\0"
            with self.assertRaises(subprocess.TimeoutExpired):
                upgrade.runtime_tools_smoke("terrace/windmill:fixture")
        self.assertIn(("podman", "stop", "--ignore", "--time=3", upgrade.RUNTIME_SMOKE), calls)
        self.assertIn(("podman", "rm", "--force", "--ignore", upgrade.RUNTIME_SMOKE), calls)

    def test_each_worker_result_must_match_its_receipt_and_runtime(self):
        for expected in (upgrade.EXPECTED_RESULT, upgrade.PYTHON_RESULT):
            original = {"success": True, "id": "retained", "result": expected}
            for change in ({"id": "other"}, {"success": False}, {"result": {}}):
                call = Mock(return_value=(200, json.dumps({**original, **change})))
                with self.assertRaises(AssertionError):
                    upgrade.require_retained_job(call, "retained", expected)
            upgrade.require_retained_job(Mock(return_value=(200, json.dumps(original))), "retained", expected)

    def test_non_guest_and_optimized_python_are_rejected(self):
        marker = Mock()
        marker.read_bytes.return_value = b"other"
        with patch.object(upgrade, "MARKER", marker), patch.object(upgrade.os, "geteuid", return_value=0):
            with self.assertRaises(RuntimeError):
                upgrade.disposable_guest()
        result = subprocess.run(
            [sys.executable, "-BO", str(PROGRAM), "--preflight"],
            cwd=ROOT, env={"PYTHONPATH": str(ROOT / "platform/windmill")},
            timeout=6, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Windmill upgrade failed during pre-upgrade browser fixture readback (RuntimeError,", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_guest_identity_active_writer_and_database_swap_each_prevent_ddl(self):
        for marker, active, oid in ((b"other", "0", "42"), (b"synthetic-windmill-upgrade-v1", "1", "42"),
                                    (b"synthetic-windmill-upgrade-v1", "0", "43")):
            with self.subTest(marker=marker, active=active, oid=oid), \
                    patch.object(upgrade, "MARKER") as location, \
                    patch.object(upgrade, "QUIET_TIMEOUT", 0), \
                    patch.object(upgrade.os, "geteuid", return_value=0), \
                    patch.object(upgrade, "sql", side_effect=[active, oid]) as sql:
                location.read_bytes.return_value = marker
                with self.assertRaises((RuntimeError, AssertionError)):
                    upgrade.destructive_sql("synthetic DDL", "42")
                self.assertTrue(all(call.args[0].startswith("SELECT ") for call in sql.call_args_list))

    def test_quiet_check_waits_for_closing_sessions_but_not_for_a_writer(self):
        with patch.object(upgrade.time, "sleep") as sleep, \
                patch.object(upgrade.time, "monotonic", side_effect=[0, 1, 2]), \
                patch.object(upgrade, "sql", side_effect=["1", "1", "0"]) as sql:
            upgrade.require_quiet()
            self.assertEqual((sql.call_count, sleep.call_count), (3, 2))
        with patch.object(upgrade.time, "sleep"), \
                patch.object(upgrade.time, "monotonic", side_effect=[0, 1, upgrade.QUIET_TIMEOUT]), \
                patch.object(upgrade, "sql", return_value="1") as sql, self.assertRaises(AssertionError):
            upgrade.require_quiet()
        self.assertEqual(sql.call_count, 2)

    def test_only_matching_quiescent_database_reaches_ddl(self):
        with patch.object(upgrade, "MARKER") as location, \
                patch.object(upgrade.os, "geteuid", return_value=0), \
                patch.object(upgrade, "sql", side_effect=["0", "42", ""]) as sql:
            location.read_bytes.return_value = b"synthetic-windmill-upgrade-v1\0"
            upgrade.destructive_sql("synthetic DDL", "42")
            self.assertEqual(sql.call_count, 3)
            sql.assert_called_with("synthetic DDL", "postgres")


if __name__ == "__main__":
    unittest.main()
