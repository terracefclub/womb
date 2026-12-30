"""Unit tests of the website environment guards and the sandbox controller."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[2] / "platform"
sys.path[:0] = [str(PLATFORM / "website-environment"), str(PLATFORM / "website-sandbox")]
import secrets_distinct  # noqa: E402
import terrace_sandbox  # noqa: E402

DOMAIN = "terrace-sandboxes.example"
HOUR = 3600


class DistinctSecrets(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def environment(self, name, **files):
        values = {"inputs/db-password": f"db-{name}", "inputs/cms.env": f"PAYLOAD_SECRET=p-{name}\nCMS_ORIGIN=https://same\nCMS_AUTH_ISSUER=same\n",
                  "inputs/web.env": f"LIFECYCLE_INTAKE_SECRET=i-{name}\n", "backup/password": f"b-{name}", **files}
        for path, value in values.items():
            target = self.root / name / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(value)
        return self.root / name

    def test_separate_environments_pass(self):
        self.assertEqual(secrets_distinct.shared([self.environment("prod"), self.environment("staging")]), [])

    def test_a_value_shared_inside_one_environment_is_fine(self):
        self.assertEqual(secrets_distinct.shared([self.environment("prod", **{"inputs/cms.env": "LIFECYCLE_INTAKE_SECRET=i-prod\n"})]), [])

    def test_missing_directories_are_ignored(self):
        self.assertEqual(secrets_distinct.shared([self.environment("prod"), self.root / "absent"]), [])

    def test_every_kind_of_secret_is_compared_without_printing_it(self):
        for path, value in {"inputs/db-password": "db-prod\n", "backup/password": "b-prod", "inputs/cms.env": "PAYLOAD_SECRET=p-prod\n",
                            "inputs/web.env": "MEMBER_AUTH_CLIENT_SECRET=p-prod\n"}.items():
            with self.subTest(path=path):
                directories = [self.environment("prod"), self.environment("staging", **{path: value})]
                output = io.StringIO()
                with contextlib.redirect_stderr(output):
                    self.assertEqual(secrets_distinct.main([str(directory) for directory in directories]), 1)
                self.assertIn(f"staging {path}", output.getvalue())
                self.assertNotIn(value.partition("=")[2].strip() or value.strip(), output.getvalue())


class FakeHost:
    """Records commands; a started container exists until it is stopped."""

    def __init__(self, root):
        self.root, self.running, self.commands, self.fail = root, set(), [], None
        self.said = {"terrace-environment-release": "Released x.\n", "test": "Native HTTPS protocol checks passed: 1 bounded assertions.\n"}

    def __call__(self, *command, check=True, timeout=None):
        self.commands.append(command)
        unit = command[-1]
        code, output = 0, ""
        if command[0] == "systemd-run":
            output = self.said.get(command[-1].rsplit("/", 1)[-1], "")
        if command[:2] == ("systemctl", "show"):
            output = "active\n" if unit in self.running else "inactive\n"
        elif command[:2] == ("systemctl", "start"):
            self.running.add(unit)
        elif command[:2] == ("systemctl", "stop"):
            self.running.discard(unit)
        elif command[:2] == ("systemctl", "is-active"):
            code = 0 if unit in self.running else 3
        elif command[0] == "rm":
            shutil.rmtree(command[-1])
        elif command[0] == "ip":
            code = 0 if f"container@{unit[3:]}.service" in self.running else 1
        if self.fail and self.fail in command:
            code = 1
            if check:
                raise RuntimeError(f"{self.fail} failed")
        return subprocess.CompletedProcess(command, code, output)


class Sandboxes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = 1_000_000.0
        self.host = FakeHost(self.root)
        tls = self.root / "tls"
        tls.mkdir()
        for name in ("cert.pem", "key.pem"):
            (tls / name).write_text(name)
        settings = {"sandboxDomain": DOMAIN, "max": 2, "idleSeconds": 12 * HOUR, "maxAgeSeconds": 72 * HOUR, "createSeconds": 1800, "tlsDirectory": str(tls)}
        self.sandboxes = terrace_sandbox.Sandboxes(settings, self.root, self.host, lambda: self.clock)
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def system(self, pull_request, revision="a" * 40, domain=DOMAIN, fill="0"):
        store = f"/nix/store/{fill * 32}-nixos-system-pr-{pull_request}"
        directory = self.root / store.lstrip("/")
        directory.mkdir(parents=True, exist_ok=True)
        hostnames = {"web": f"pr-{pull_request}.{domain}", "cms": f"cms-pr-{pull_request}.{domain}", "identity": f"id-pr-{pull_request}.{domain}"}
        (directory / "terrace-sandbox.json").write_text(json.dumps({"pullRequest": pull_request, "revision": revision, "hostnames": hostnames}))
        return store

    def names(self):
        return self.sandboxes.known()

    def assertGone(self, name):
        self.assertEqual(self.sandboxes.residue(name), [])
        self.assertNotIn(name, self.names())
        self.assertEqual([path for path in self.root.rglob(f"*{name}*") if not path.name.endswith(".lock") and "nix/store" not in str(path)], [])

    def test_create_routes_only_after_the_release_and_destroy_leaves_nothing(self):
        result = self.sandboxes.create(7, self.system(7))
        self.assertEqual(result["status"], "ready")
        order = [command[:2] for command in self.host.commands]
        self.assertLess(order.index(("systemd-run", "--machine=pr-7")), order.index(("systemctl", "reload")))
        self.assertIn("pr-7.terrace-sandboxes.example 10.231.101.2:443;", (self.sandboxes.routes / "pr-7.conf").read_text())
        key = self.sandboxes.containers / "pr-7/var/lib/terrace-environment/tls/key.pem"
        self.assertEqual(key.stat().st_mode & 0o777, 0o400)
        self.assertTrue(self.sandboxes.destroy(7))
        self.assertGone("pr-7")
        self.assertFalse(self.sandboxes.destroy(7))

    def test_commands_for_a_sandbox_run_under_its_own_systemd(self):
        # There they are in its cgroup, under its memory limit. Entering its namespaces from here would not be.
        self.sandboxes.create(7, self.system(7))
        self.sandboxes.certificates()
        self.sandboxes.check(7)
        inside = [command for command in self.host.commands if command[0] in ("systemd-run", "nixos-container")]
        self.assertEqual([command[:2] for command in inside], [("systemd-run", "--machine=pr-7")] * 3)
        self.assertEqual([command[-1].rsplit("/", 1)[-1] for command in inside], ["terrace-environment-release", "nginx.service", "test"])
        self.assertTrue(any(word.startswith("--setenv=TERRACE_SYNTHETIC_PHASE=-") for word in inside[-1]))

    def test_a_command_that_ended_without_finishing_is_a_failure(self):
        # A sandbox shutting down stops its units cleanly: systemd-run then reports success.
        self.sandboxes.create(7, self.system(7))
        self.host.said["test"] = ""
        with self.assertRaisesRegex(RuntimeError, "did not finish"):
            self.sandboxes.check(7)
        self.host.said["terrace-environment-release"] = ""
        with self.assertRaises(RuntimeError):
            self.sandboxes.create(8, self.system(8))
        self.assertGone("pr-8")

    def test_update_replaces_the_sandbox_from_scratch(self):
        self.sandboxes.create(7, self.system(7))
        old = self.sandboxes.containers / "pr-7/var/lib/postgresql"
        old.mkdir()
        result = self.sandboxes.create(7, self.system(7, "b" * 40, fill="1"))
        self.assertEqual(result["revision"], "b" * 40)
        self.assertFalse(old.exists())
        self.assertEqual(self.names(), ["pr-7"])

    def test_two_pull_requests_of_one_branch_keep_their_own_sandboxes(self):
        # Same head, so the same revision can be offered for both: only the number keys a sandbox.
        self.sandboxes.create(7, self.system(7))
        self.sandboxes.create(8, self.system(8))
        self.assertEqual(self.names(), ["pr-7", "pr-8"])
        kept = self.sandboxes.containers / "pr-7/var/lib/postgresql"
        kept.mkdir()
        self.sandboxes.create(8, self.system(8, "b" * 40, fill="1"))
        self.assertTrue(kept.exists())
        self.assertEqual([self.sandboxes.read(name)["revision"] for name in self.names()], ["a" * 40, "b" * 40])
        self.sandboxes.destroy(8)
        self.assertGone("pr-8")
        self.assertEqual(self.sandboxes.read("pr-7")["status"], "ready")
        self.assertIn(f"pr-7.{DOMAIN} ", (self.sandboxes.routes / "pr-7.conf").read_text())

    def test_every_sandbox_runs_in_a_user_namespace_of_its_own(self):
        self.sandboxes.create(7, self.system(7))
        configuration = (self.root / "etc/nixos-containers/pr-7.conf").read_text()
        self.assertIn("EXTRA_NSPAWN_FLAGS='--private-users=pick --private-users-ownership=chown --inaccessible=", configuration)
        settings = self.root / "run/systemd/system/container@pr-7.service.d"
        self.assertEqual((settings / "sandbox.conf").read_text(), "[Service]\nRestart=no\nRestartForceExitStatus=\n")
        # What an interrupted removal may leave is still found.
        for name, path in self.sandboxes.files("pr-7").items():
            if name != "unit settings":
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        self.assertEqual(self.names(), ["pr-7"])
        self.sandboxes.destroy(7)
        self.assertGone("pr-7")

    def test_a_hostile_machine_id_cannot_block_removal(self):
        plants = {"a pipe": os.mkfifo, "a link to an endless file": lambda path: path.symlink_to("/dev/zero"), "not text": lambda path: path.write_bytes(b"\xff" * 32),
                  "a directory": Path.mkdir}
        for number, (what, plant) in enumerate(plants.items(), 1):
            with self.subTest(what):
                self.sandboxes.create(number, self.system(number))
                directory = self.sandboxes.containers / f"pr-{number}/etc"
                directory.mkdir()
                plant(directory / "machine-id")
                self.assertTrue(self.sandboxes.destroy(number))
                self.assertGone(f"pr-{number}")
                # Whatever it nested there is left to rm, which walks any depth.
                self.assertIn(("rm", "-rf", "--one-file-system", "--", str(self.sandboxes.containers / f"pr-{number}")), self.host.commands)

    def test_commands_get_no_input_or_environment_of_the_caller(self):
        script = 'import os, sys; sys.stdout.buffer.write(repr((sys.stdin.read(), "TERRACE_CALLER" in os.environ, os.getsid(0) == os.getpid())).encode() + b"\\xff")'
        with unittest.mock.patch.dict(os.environ, {"TERRACE_CALLER": "private"}):
            output = terrace_sandbox.Sandboxes._run(sys.executable, "-c", script).stdout
        self.assertEqual(output, "('', False, True)\ufffd")

    def test_the_cap_refuses_and_evicts_nothing(self):
        self.sandboxes.create(7, self.system(7))
        self.sandboxes.create(8, self.system(8))
        with self.assertRaisesRegex(terrace_sandbox.Refused, "All 2 sandboxes"):
            self.sandboxes.create(9, self.system(9))
        self.assertEqual(self.names(), ["pr-7", "pr-8"])
        self.assertGone("pr-9")
        self.sandboxes.create(8, self.system(8, "b" * 40))
        self.sandboxes.destroy(7)
        self.sandboxes.create(9, self.system(9))
        slots = {name: self.sandboxes.read(name)["slot"] for name in self.names()}
        self.assertEqual(sorted(slots.values()), [1, 2])

    def test_a_failed_start_or_release_leaves_nothing(self):
        for step in ("start", "systemd-run", "reload"):
            with self.subTest(step=step):
                self.host.fail = step
                with self.assertRaises(RuntimeError):
                    self.sandboxes.create(7, self.system(7))
                self.assertGone("pr-7")

    def test_foreign_systems_are_refused_before_anything_changes(self):
        for system in ["/etc", "/nix/store/../etc", self.system(8), self.system(7, domain="terracefclub.org"), "/nix/store/" + "2" * 32 + "-absent"]:
            with self.subTest(system=system), self.assertRaises(terrace_sandbox.Refused):
                self.sandboxes.create(7, system)
        self.assertEqual(self.host.commands, [])

    def test_idle_age_and_activity(self):
        self.sandboxes.create(7, self.system(7))
        activity = self.sandboxes.files("pr-7")["activity"]
        activity.parent.mkdir(parents=True)
        activity.write_text("")
        self.clock += 11 * HOUR
        os.utime(activity, (self.clock, self.clock))
        self.clock += 11 * HOUR
        self.assertEqual(self.sandboxes.reap(), [])
        self.clock += 2 * HOUR
        self.assertEqual(self.sandboxes.reap(), [("pr-7", "idle")])
        self.assertGone("pr-7")
        self.sandboxes.create(7, self.system(7))
        activity.write_text("")
        self.clock += 73 * HOUR
        os.utime(activity, (self.clock, self.clock))
        self.assertEqual(self.sandboxes.reap(), [("pr-7", "too old")])

    def test_stopped_interrupted_and_unknown_sandboxes_are_removed(self):
        self.sandboxes.create(7, self.system(7))
        self.host.running.clear()
        self.assertEqual(self.sandboxes.reap(), [("pr-7", "not running")])
        self.sandboxes.create(8, self.system(8))
        self.sandboxes.write("pr-8", {**self.sandboxes.read("pr-8"), "status": "creating"})
        self.assertEqual(self.sandboxes.reap(), [])
        self.clock += HOUR
        self.assertEqual(self.sandboxes.reap(), [("pr-8", "creation did not finish")])
        (self.sandboxes.containers / "pr-9").mkdir()
        (self.sandboxes.containers / "prod").mkdir()
        self.assertEqual(self.sandboxes.reap(), [("pr-9", "unknown")])
        self.assertTrue((self.sandboxes.containers / "prod").exists())

    def test_a_sandbox_being_changed_is_left_alone(self):
        self.sandboxes.create(7, self.system(7))
        self.clock += 100 * HOUR
        with self.sandboxes.lock("pr-7"):
            self.assertEqual(self.sandboxes.reap(), [])
        self.assertEqual(self.sandboxes.reap(), [("pr-7", "too old")])

    def test_a_rotated_log_still_counts_as_activity(self):
        self.sandboxes.create(7, self.system(7))
        activity = self.sandboxes.files("pr-7")["activity"]
        activity.parent.mkdir(parents=True)
        self.clock += 11 * HOUR
        rotated = activity.with_name(activity.name + ".1")
        rotated.write_text("")
        os.utime(rotated, (self.clock, self.clock))
        self.clock += 11 * HOUR
        self.assertEqual(self.sandboxes.reap(), [])

    def test_a_stuck_sandbox_does_not_block_another(self):
        self.sandboxes.create(7, self.system(7))
        self.clock += 100 * HOUR
        self.sandboxes.run = lambda *command, **options: subprocess.CompletedProcess(command, 0, "") if command == ("systemctl", "stop", "container@pr-7.service") else self.host(*command, **options)
        self.assertEqual(self.sandboxes.create(8, self.system(8))["status"], "ready")
        self.assertEqual(self.names(), ["pr-7", "pr-8"])

    def test_a_container_that_will_not_stop_stays_recorded_and_counted(self):
        self.sandboxes.create(7, self.system(7))
        self.sandboxes.run = lambda *command, **options: subprocess.CompletedProcess(command, 0, "") if command[1] == "stop" else self.host(*command, **options)
        with self.assertRaisesRegex(RuntimeError, "pr-7 is still running"):
            self.sandboxes.destroy(7)
        self.assertEqual(self.names(), ["pr-7"])
        self.assertTrue((self.sandboxes.containers / "pr-7").exists())
        self.sandboxes.run = self.host
        self.sandboxes.destroy(7)
        self.assertGone("pr-7")

    def test_rotated_activity_logs_are_removed_for_this_sandbox_only(self):
        self.sandboxes.create(7, self.system(7))
        logs = self.root / "var/log/nginx"
        logs.mkdir(parents=True)
        for name in ("sandbox-pr-7.log", "sandbox-pr-7.log.1.gz", "sandbox-pr-77.log.1.gz"):
            (logs / name).write_text("")
        self.sandboxes.destroy(7)
        self.assertEqual([path.name for path in logs.iterdir()], ["sandbox-pr-77.log.1.gz"])

    def test_a_destroy_during_creation_wins(self):
        # The name is locked before anything else, so a close event waits for the creation and then removes it.
        seen = []
        self.sandboxes.reap = lambda: seen.append(self.locked("pr-7"))
        self.sandboxes.create(7, self.system(7))
        self.assertEqual(seen, [True])
        self.sandboxes.destroy(7)
        self.assertGone("pr-7")

    def locked(self, name):
        with self.sandboxes.lock(name, wait=False) as held:
            return not held

    def test_a_renewed_certificate_reaches_running_sandboxes_only(self):
        self.sandboxes.create(7, self.system(7))
        self.sandboxes.create(8, self.system(8))
        self.sandboxes.write("pr-8", {**self.sandboxes.read("pr-8"), "status": "creating"})
        for name in ("cert.pem", "key.pem"):
            (self.root / "tls" / name).write_text("renewed")
        self.host.commands.clear()
        self.sandboxes.certificates()
        held = {name: (self.sandboxes.containers / name / "var/lib/terrace-environment/tls/key.pem") for name in self.names()}
        self.assertEqual({name: path.read_text() for name, path in held.items()}, {"pr-7": "renewed", "pr-8": "key.pem"})
        self.assertEqual(held["pr-7"].stat().st_mode & 0o777, 0o400)
        self.assertEqual([command[1] for command in self.host.commands], ["--machine=pr-7"])

    def test_a_certificate_is_never_written_through_a_planted_link(self):
        self.sandboxes.create(7, self.system(7))
        outside = self.root / "outside"
        outside.mkdir()
        tls = self.sandboxes.containers / "pr-7/var/lib/terrace-environment/tls"
        (tls / "key.pem").unlink()
        (tls / "key.pem").symlink_to(outside / "key.pem")
        self.sandboxes.certificates()
        self.assertEqual(list(outside.iterdir()), [])
        for file in tls.iterdir():
            file.unlink()
        tls.rmdir()
        tls.symlink_to(outside)
        with self.assertRaises(RuntimeError):
            self.sandboxes.certificates()
        self.assertEqual(list(outside.iterdir()), [])

    def test_a_ci_key_can_only_name_a_pull_request_and_a_revision(self):
        sha = "a" * 40
        program = ["/run/wrappers/bin/sudo", "-n", "--", "/run/current-system/sw/bin/terrace-sandbox-request"]
        self.assertEqual(terrace_sandbox.gate(f"terrace-sandbox-request create 7 {sha}"), [*program, "create", "7", sha])
        for action in ("check", "destroy"):
            self.assertEqual(terrace_sandbox.gate(f"terrace-sandbox-request {action} 7"), [*program, action, "7"])
        for command in (None, "", "bash", "nix-store --serve --write", "terrace-sandbox list", "terrace-sandbox create 7 /nix/store/x", "terrace-sandbox-request",
                        "terrace-sandbox-request list", "terrace-sandbox-request destroy 7\n", "terrace-sandbox-request destroy 7\nid", "terrace-sandbox-request destroy 7;id",
                        "terrace-sandbox-request destroy \u0667", "terrace-sandbox-request destroy 07", "terrace-sandbox-request destroy ../7", "terrace-sandbox-request create 7",
                        f"terrace-sandbox-request create 7 {sha}0", f"terrace-sandbox-request create 7 {sha} x", f"terrace-sandbox-request create 7/../8 {sha}",
                        f"terrace-sandbox-request create pr-7 {sha}", "terrace-sandbox-request create 7 /nix/store/x"):
            with self.subTest(command=command), self.assertRaises(terrace_sandbox.Refused):
                terrace_sandbox.gate(command)

    def test_an_upload_has_exactly_the_expected_files(self):
        limits = {"a/b.ts": 4, "web.tar.gz": 8}
        def receive(data):
            directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
            terrace_sandbox.receive(io.BytesIO(data), directory, limits)
            return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
        self.assertEqual(receive(b'{"a/b.ts": 2, "web.tar.gz": 3}\nhiyou'), {"a/b.ts": b"hi", "web.tar.gz": b"you"})
        for data in (b"", b"{}\n", b"[1]\n", b"x\n", b'{"a/b.ts": 2, "web.tar.gz": 3}', b'{"web.tar.gz": 3, "a/b.ts": 2}\nyouhi', b'{"a/b.ts": 2, "web.tar.gz": 3}\nhiyo',
                     b'{"a/b.ts": 2, "web.tar.gz": 3}\nhiyou!', b'{"a/b.ts": 5, "web.tar.gz": 3}\nhellohey', b'{"a/b.ts": true, "web.tar.gz": 3}\nxyou',
                     b'{"a/b.ts": 0, "web.tar.gz": 3}\nyou', b'{"a/b.ts": 2, "../x": 3}\nhiyou', b'{"a/b.ts": 2, "web.tar.gz": 3, "../x": 1}\nhiyou1'):
            with self.subTest(data=data), self.assertRaises(terrace_sandbox.Refused):
                receive(data)

    def test_the_host_builds_while_it_holds_the_pull_request(self):
        def build():
            self.assertTrue(self.locked("pr-7"))
            return self.system(7)
        self.assertEqual(self.sandboxes.create(7, build)["status"], "ready")
        def failing():
            raise terrace_sandbox.Refused("The upload was not accepted.")
        with self.assertRaises(terrace_sandbox.Refused):
            self.sandboxes.create(7, failing)
        # A full host refuses before it builds anything.
        self.sandboxes.create(8, self.system(8))
        with self.assertRaises(terrace_sandbox.Full):
            self.sandboxes.create(9, lambda: self.fail("built"))
        self.assertEqual(self.sandboxes.read("pr-7")["status"], "ready")

    def test_only_sandbox_names_can_be_removed(self):
        for name in ("prod", "staging", "pr-0", "pr-7/../prod", "pr-7\n"):
            with self.subTest(name=name), self.assertRaises(terrace_sandbox.Refused):
                self.sandboxes.remove(name)


if __name__ == "__main__":
    unittest.main()
