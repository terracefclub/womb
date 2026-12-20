"""Offline tests for the app's bounded controller and native protocol logic."""

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_pair_app as app
import rehearsal_pair_app_probe as probe
from test_rehearsal_pair_hold import NOW, pair


HEADERS = {"Cache-Control": "private, no-store"}
USERS = {name: {"username": name, "roles": roles, "email": f"{name}@terrace.invalid",
                "password": pair.digest([name, "synthetic"])} for name, roles in probe.FIXTURE_ROLES.items()}


def fixture_response(status, **headers):
    return status, {**HEADERS, **headers}, b""


class RecordingClient:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def request(self, *args, **kwargs):
        self.requests.append((args, kwargs))
        return next(self.responses)


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.state = {key: pair.digest(key) for key in pair.ROLE_DATA["app"]}
        self.calls = []
        self.ports = []
        self.open_port = 22
        self.operator = app.PairApp(self.ssh, now=lambda: NOW, connect=self.connect)

    def ssh(self, call, endpoint, script, args, **kwargs):
        self.calls.append((call.step, endpoint.host.phase, script, args, kwargs))
        return json.dumps(self.state).encode()

    def connect(self, address, timeout):
        self.assertEqual(timeout, 2)
        self.ports.append(address)
        if address[1] == self.open_port or address[1] == 22:
            from contextlib import nullcontext
            return nullcontext()
        raise TimeoutError

    def endpoint(self, phase, role="app"):
        return SimpleNamespace(host=pair.Host(phase, role, 10, 11), address="192.0.2.5")

    def call(self, step, cancelled=False):
        return SimpleNamespace(step=step, deadline=1000, monotonic=lambda: 0, interrupted=lambda: cancelled)

    def test_seed_and_observe_use_production_probe_with_positive_control(self):
        seed = self.operator.seed(self.call("seed-and-check"), self.endpoint("original"))
        observed = self.operator.observe(self.call("verify-replacement"), self.endpoint("replacement"))
        self.assertEqual(seed, observed)
        self.assertEqual(seed.state, self.state)
        self.assertEqual(seed.observed_at, NOW)
        self.assertEqual(seed.checks, dict.fromkeys(app.APP_CHECKS, True))
        self.assertEqual([item[3][1] for item in self.calls], ["seed", "observe"])
        self.assertIn("exec python3 -I -B", self.calls[0][2])
        self.assertIn("def seed_users", self.calls[0][3][0])
        self.assertIn("def signing_identity", self.calls[0][3][0])
        self.assertEqual([port for _, port in self.ports], [22, *probe.PRIVATE_PORTS, 22] * 2)

    def test_debug_values_malformed_state_or_exposed_private_listener_are_rejected(self):
        self.state["forbidden"] = "synthetic private value"
        with self.assertRaisesRegex(pair.Refused, "^synthetic application witness did not verify$"):
            self.operator.seed(self.call("seed-and-check"), self.endpoint("original"))
        self.assertFalse(self.ports)
        self.state.pop("forbidden")
        self.open_port = 13048
        with self.assertRaises(pair.Refused):
            self.operator.seed(self.call("seed-and-check"), self.endpoint("original"))

    def test_wrong_role_never_connects(self):
        with self.assertRaises(pair.Refused):
            self.operator.observe(self.call("verify-replacement"), self.endpoint("replacement", "relay"))
        self.assertFalse(self.calls)


class ProtocolTest(unittest.TestCase):
    def test_browser_login_checks_pkce_and_does_not_follow_external_actions(self):
        state = {"redirect_uri": probe.WEB + "/auth/callback", "code_challenge_method": "S256",
                 "state": "synthetic-state", "nonce": "synthetic-nonce"}
        auth = probe.REALM + "/protocol/openid-connect/auth?" + probe.urlencode(state)
        form = b'<form id="kc-form-login" action="https://outside.invalid/fake"></form>'
        client = RecordingClient([fixture_response(303, Location=auth), (200, HEADERS, form)])
        with patch.object(probe, "Client", return_value=client), self.assertRaises(ValueError):
            probe.login(USERS[probe.MEMBER], probe.WEB)
        self.assertEqual(len(client.requests), 2)
        self.assertNotIn(USERS[probe.MEMBER]["password"], repr(client.requests))

    def test_login_posts_only_to_the_exact_identity_origin_and_follows_own_callback(self):
        state = {"redirect_uri": probe.CMS + "/api/editorial/callback", "code_challenge_method": "S256",
                 "state": "synthetic-state", "nonce": "synthetic-nonce"}
        auth = probe.REALM + "/protocol/openid-connect/auth?" + probe.urlencode(state)
        action = probe.REALM + "/login-actions/authenticate"
        callback = probe.CMS + "/api/editorial/callback?code=synthetic&state=synthetic-state"
        form = f'<form id="kc-form-login" action="{action}"><input type="hidden" name="known" value="yes"></form>'.encode()
        client = RecordingClient([fixture_response(303, Location=auth), (200, HEADERS, form),
                                  fixture_response(303, Location=callback), fixture_response(303)])
        with patch.object(probe, "Client", return_value=client):
            _, status = probe.login(USERS[probe.EDITOR], probe.CMS)
        self.assertEqual(status, 303)
        self.assertEqual(client.requests[2][0][0], action)
        self.assertEqual(client.requests[3][0][0], callback)
        self.assertIn("known=yes", client.requests[2][0][2].decode())

    def test_native_multipart_uses_private_fixture_bytes_and_matching_origin(self):
        response = json.dumps({"doc": {"filename": probe.MEDIA}}).encode()
        editor = RecordingClient([(201, HEADERS, response)])
        probe.upload(editor)
        (target, method, body, headers), _ = editor.requests[0]
        self.assertEqual((target, method, headers["Origin"]), (probe.CMS + "/api/media", "POST", probe.CMS))
        self.assertIn(probe.PNG, body)
        self.assertIn(b'"public": false', body)
        self.assertIn(b'name="_payload"', body)

    def test_native_private_listener_check_refuses_wildcard_or_missing_bindings(self):
        def check(addresses):
            output = "\n".join(f"LISTEN 0 128 {address}:{port} 0.0.0.0:*"
                               for port, address in addresses)
            result = subprocess.CompletedProcess(["ss"], 0, stdout=output.encode())
            with patch.object(probe.subprocess, "run", return_value=result):
                return probe.private_listeners()

        values = [(port, "127.0.0.1") for port in probe.PRIVATE_PORTS]
        self.assertTrue(check(values))
        self.assertTrue(check([(8088, "[::ffff:127.0.0.1]"), *values[1:]]))
        self.assertFalse(check([(8088, "[::ffff:192.0.2.1]"), *values[1:]]))
        self.assertFalse(check([*values, (8088, "[::]")]))
        self.assertFalse(check(values[:-1]))
        self.assertFalse(check([(probe.PRIVATE_PORTS[0], "0.0.0.0"), *values[1:]]))

    def test_native_scope_guard_refuses_any_production_profile_before_reading_credentials(self):
        document = json.dumps({"role": "app", "instance": "production", "hostName": "app"}).encode()
        with (patch.object(Path, "read_bytes", return_value=document),
              patch.object(probe.os, "geteuid", return_value=0),
              patch.object(probe, "credentials") as credentials):
            with self.assertRaises(ValueError):
                probe.run("seed")
            credentials.assert_not_called()

    def test_timeout_or_uncertain_ssh_never_returns_an_access_result(self):
        fixture = ControllerTest()
        fixture.setUp()
        with patch.object(fixture.operator, "ssh", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                fixture.operator.seed(fixture.call("seed-and-check"), fixture.endpoint("original"))
        self.assertFalse(fixture.ports)


if __name__ == "__main__":
    unittest.main()
